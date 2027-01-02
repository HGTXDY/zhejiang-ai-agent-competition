import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { autoUpdate, flip, FloatingPortal, offset, shift, useDismiss, useFloating, useFocus, useHover, useInteractions, useRole } from '@floating-ui/react'
import type { DashboardTask, TimelineResource } from '../types/contracts'
import { formatDuration, formatResources } from '../lib/presentation'

interface Props {
  tasks: DashboardTask[]
  resources: TimelineResource[]
  selectedId: string | null
  resourceFilter: string
  targetTime?: string
  onSelect: (task: DashboardTask) => void
  onResourceFilterChange?: (value: string) => void
}

type ViewMode = 'nodes' | 'log'

interface DishLane { id: string; label: string; tasks: DashboardTask[]; subrows: DashboardTask[][] }
interface TimeScale {
  start: number
  end: number
  totalPx: number
  x: (offset: number) => number
  majorTicks: { offset: number; label: string }[]
  minorTicks: { offset: number; label: string; x: number; row: number; kind: 'start' | 'end' }[]
  minWidth: number
  finishStart: number
  finishLeft: number
  finishWidth: number
}
interface BlockPosition { left: number; width: number; top?: number; height?: number; totalPx?: number }
type TaskKind = 'manual' | 'automatic' | 'waiting' | 'idle'

const MIN_WINDOW = 900
const WINDOW_UNIT = 300
const TICK_STEPS = [300, 600, 900, 1800, 3600, 7200, 10800]
const MAX_TICKS = 5
const FINISH_WINDOW_SEC = 300
const statusLabel: Record<DashboardTask['status'], string> = { PENDING: '待执行', LOCKED: '已排期', RUNNING: '执行中', DELAYED: '已延迟', COMPLETED: '已完成', EXCEPTION: '异常', CANCELLED: '已取消' }
const knownDishLabels: Record<string, string> = {
  braised_ribs: '红烧排骨', steamed_fish: '清蒸鲈鱼', baked_wings: '烤鸡翅', garlic_broccoli: '蒜蓉西兰花', mapo_tofu: '麻婆豆腐',
}
const processWords = /(预处理|备料|改刀|切配|装盘|腌制|焯水|烹制|烹饪|蒸制|清蒸|烘烤|烤制|翻炒|炒制|炖煮|收汁|完成)$/
const waitingWords = /(泡发|浸泡|醒面|静置|发酵|腌制|冷藏|解冻|等待|焖|焖制|入味)/
const preparationWords = /(预处理|备料|改刀|切配|装盘|处理|清洗|切成|去皮|去骨)/

const parseClock = (value?: string) => value && /^\d{2}:\d{2}$/.test(value) ? Number(value.slice(0, 2)) * 60 + Number(value.slice(3)) : null
const clockAt = (offsetSec: number, targetTime: string | undefined, planEndSec: number) => {
  const targetMinutes = parseClock(targetTime)
  if (targetMinutes == null) return `开始后 ${Math.round(offsetSec / 60)} 分`
  const absoluteMinutes = targetMinutes - planEndSec / 60 + offsetSec / 60
  const normalized = (Math.round(absoluteMinutes) % 1440 + 1440) % 1440
  return `${String(Math.floor(normalized / 60)).padStart(2, '0')}:${String(normalized % 60).padStart(2, '0')}`
}
const friendlyDishName = (dishId: string, tasks: DashboardTask[], index: number) => {
  const explicit = tasks.find(task => task.dish_name)?.dish_name
  if (explicit) return explicit
  if (knownDishLabels[dishId]) return knownDishLabels[dishId]
  const candidate = tasks.map(task => task.action.replace(processWords, '').trim()).filter(Boolean).sort((a, b) => b.length - a.length)[0]
  return candidate || `第 ${index + 1} 道菜`
}
const packSubrows = (tasks: DashboardTask[]) => {
  const rows: DashboardTask[][] = []
  for (const task of [...tasks].sort((a, b) => a.start_offset_sec - b.start_offset_sec || a.end_offset_sec - b.end_offset_sec)) {
    const available = rows.find(row => row[row.length - 1].end_offset_sec <= task.start_offset_sec)
    if (available) available.push(task)
    else rows.push([task])
  }
  return rows
}
const taskKind = (task: DashboardTask): TaskKind => {
  if (!task.assigned_resources.length) return 'idle'
  if (waitingWords.test(task.action)) return 'waiting'
  return task.assigned_resources.some(id => id.startsWith('operator_')) ? 'manual' : 'automatic'
}
/**
 * The axis is a real 10-minute grid: each major cell is exactly ten minutes
 * wide. Inside a cell, every task deadline (end time) is listed on its own
 * minor tick. A cell with several deadlines therefore shows several times,
 * instead of compressing the axis or merging the tasks.
 */
function buildTimeScale(tasks: DashboardTask[], planStart: number, planEnd: number, targetTime?: string): TimeScale {
  const targetMinutes = parseClock(targetTime)
  const baseMinutes = targetMinutes == null ? 0 : targetMinutes - planEnd / 60
  const absoluteMinutes = (offset: number) => baseMinutes + offset / 60
  const offsetAt = (minutes: number) => (minutes - baseMinutes) * 60
  const startAbsolute = Math.floor(absoluteMinutes(planStart) / 10) * 10
  const endAbsolute = Math.ceil(absoluteMinutes(planEnd) / 10) * 10
  const start = offsetAt(startAbsolute)
  const end = offsetAt(endAbsolute)
  const span = Math.max(1, end - start)
  const pxPerMinute = 24
  const totalPx = Math.max(1080, Math.round(span / 60 * pxPerMinute))
  const x = (offset: number) => Math.max(0, Math.min(100, (offset - start) / span * 100))

  const majorTicks: { offset: number; label: string }[] = []
  const majorLabels = new Set<string>()
  for (let minute = startAbsolute; minute <= endAbsolute; minute += 10) {
    const offset = offsetAt(minute)
    const label = clockAt(offset, targetTime, planEnd)
    majorTicks.push({ offset, label })
    majorLabels.add(label)
  }

  // Deadlines inside a 10-minute cell are kept as separate minor ticks.
  const minorMap = new Map<string, { offset: number; label: string; kind: 'start' | 'end' }>()
  const addMinor = (offset: number, kind: 'start' | 'end') => {
    if (offset < start || offset > end) return
    if (majorTicks.some(tick => Math.abs(tick.offset - offset) < 1)) return
    const label = clockAt(offset, targetTime, planEnd)
    if (majorLabels.has(label) || minorMap.has(label)) return
    minorMap.set(label, { offset, label, kind })
  }
  addMinor(planStart, 'start')
  tasks.forEach(task => addMinor(task.end_offset_sec, 'end'))
  addMinor(planEnd, 'end')
  const minorTicks = [...minorMap.values()].sort((a, b) => a.offset - b.offset).map(tick => ({ ...tick, x: x(tick.offset), row: 0 }))
  const rowEnds = [-Infinity, -Infinity, -Infinity]
  minorTicks.forEach(tick => {
    const widthPct = (tick.label.length * 5.6 + 10) / totalPx * 100
    let row = rowEnds.findIndex(right => right + 0.4 <= tick.x)
    if (row < 0) row = rowEnds.length - 1
    tick.row = row
    rowEnds[row] = tick.x + widthPct
  })

  const finishStart = Math.max(start, planEnd - FINISH_WINDOW_SEC)
  const finishLeft = x(finishStart)
  return { start, end, totalPx, x, majorTicks, minorTicks, minWidth: totalPx, finishStart, finishLeft, finishWidth: 100 - finishLeft }
}

function TaskBlock({ task, dishName, tone, selected, viewMode, windowSize, planEnd, targetTime, position, onSelect, risk, hovered, onHover }: {
  task: DashboardTask; dishName: string; tone: TimelineResource['tone']; selected: boolean; viewMode: ViewMode; windowSize: number; planEnd: number; targetTime?: string; position?: BlockPosition; onSelect: () => void; risk: boolean; hovered: boolean; onHover: (id: string | null) => void
}) {
  const [open, setOpen] = useState(false)
  const { refs, floatingStyles, context } = useFloating({ open, onOpenChange: setOpen, placement: 'top', whileElementsMounted: autoUpdate, middleware: [offset(10), flip({ padding: 12 }), shift({ padding: 12 })] })
  const hover = useHover(context, { move: false, delay: { open: 120, close: 80 } })
  const focus = useFocus(context)
  const dismiss = useDismiss(context)
  const role = useRole(context, { role: 'tooltip' })
  const { getReferenceProps, getFloatingProps } = useInteractions([hover, focus, dismiss, role])
  const referenceProps = getReferenceProps({
    onMouseEnter: () => onHover(task.task_id),
    onMouseLeave: () => onHover(null),
  })
  const start = clockAt(task.start_offset_sec, targetTime, planEnd)
  const end = clockAt(task.end_offset_sec, targetTime, planEnd)
  const resources = formatResources(task.assigned_resources)
  const kind = taskKind(task)
  const aria = `${dishName}，${task.action}，${statusLabel[task.status]}，${start}至${end}，使用${resources}`
  const left = task.start_offset_sec / windowSize * 100
  const width = Math.max((task.end_offset_sec - task.start_offset_sec) / windowSize * 100, 1.15)
  const style = viewMode === 'log'
    ? undefined
    : position
      ? { left: `${position.left}%`, width: `${Math.max(position.width, 0.12)}%`, top: position.top != null ? `${position.top}px` : undefined, height: position.height != null ? `${position.height}px` : undefined }
      : { left: `${left}%`, width: `${width}%` }
  const totalPx = position?.totalPx
  let calloutPlacement: 'inside' | 'right' | 'left' = 'right'
  if (position && totalPx) {
    const barLeft = position.left / 100 * totalPx
    const barWidth = Math.max(position.width, 0.12) / 100 * totalPx
    const barRight = barLeft + barWidth
    const estimate = Math.min(620, 92 + task.action.length * 10.5)
    if (barWidth >= estimate + 16) calloutPlacement = 'inside'
    else if (barRight + 10 + estimate <= totalPx) calloutPlacement = 'right'
    else if (barLeft - 10 - estimate >= 0) calloutPlacement = 'left'
    else calloutPlacement = 'inside'
  }
  const calloutStyle = calloutPlacement === 'right' ? { left: 'calc(100% + 10px)' } : calloutPlacement === 'left' ? { right: 'calc(100% + 10px)' } : { left: '6px' }
  return <>
    <button
      ref={refs.setReference}
      type="button"
      aria-label={aria}
      title={`${task.action} · ${statusLabel[task.status]} · ${start}–${end}`}
      className={`task-bar ${tone} kind-${kind} ${task.status.toLowerCase()} ${task.locked ? 'locked' : ''} ${selected ? 'selected' : ''} ${risk ? 'buffer-risk' : ''} ${hovered ? 'linked' : ''} ${viewMode === 'log' ? 'browse' : 'gantt-bar'}`}
      style={style}
      onClick={onSelect}
      {...referenceProps}
    >
      {viewMode === 'log'
        ? <><small>{start}–{end}</small><b>{task.action}</b>{risk && <i className="buffer-warning" aria-label="缓冲不足">!</i>}</>
        : <><span className={`task-callout ${calloutPlacement}`} style={calloutStyle}>{start}–{end} · {task.action}</span>{risk && <i className="buffer-warning" aria-label="缓冲不足">!</i>}</>}
    </button>
    {open && <FloatingPortal><div ref={refs.setFloating} style={floatingStyles} className="timeline-tooltip" {...getFloatingProps()}>
      <div className="tooltip-heading"><span>{dishName}</span><em className={`${task.status.toLowerCase()} kind-${kind}`}>{statusLabel[task.status]}</em></div>
      <strong>{task.action}</strong>
      <dl><div><dt>安排时间</dt><dd>{start}–{end} · {formatDuration(task.end_offset_sec - task.start_offset_sec)}</dd></div><div><dt>需要使用</dt><dd>{resources || '无人占用'}</dd></div><div><dt>任务类型</dt><dd>{kind === 'manual' ? '人工参与' : kind === 'automatic' ? '设备执行' : kind === 'waiting' ? '等待 / 静置' : '空闲时间'}</dd></div></dl>
      {risk && <p className="tooltip-warning">前后步骤间隔不足 5 分钟，存在延迟传导风险</p>}
      <p>{kind === 'manual' ? '这一步需要你参与操作' : kind === 'automatic' ? '这一步由设备自动执行' : kind === 'waiting' ? '这段时间无需持续操作' : '这段时间不占用设备和人力'}</p>
    </div></FloatingPortal>}
  </>
}

function ResourceBlock({ task, dishName, windowSize, resource, targetTime, planEnd, position, onSelect, hovered, onHover }: { task: DashboardTask; dishName: string; windowSize: number; resource: TimelineResource; targetTime?: string; planEnd: number; position?: BlockPosition; onSelect: () => void; hovered: boolean; onHover: (id: string | null) => void }) {
  const start = clockAt(task.start_offset_sec, targetTime, planEnd)
  const end = clockAt(task.end_offset_sec, targetTime, planEnd)
  const style = position
    ? { left: `${position.left}%`, width: `${Math.max(position.width, 0.6)}%` }
    : { left: `${task.start_offset_sec / windowSize * 100}%`, width: `${Math.max((task.end_offset_sec - task.start_offset_sec) / windowSize * 100, 1.15)}%` }
  return <button type="button" className={`resource-task ${resource.tone} ${task.status.toLowerCase()} ${hovered ? 'linked' : ''}`} title={`${task.action} · ${start}–${end}`} onClick={onSelect} onMouseEnter={() => onHover(task.task_id)} onMouseLeave={() => onHover(null)} style={style}><span>{dishName}</span></button>
}

function NodeAxis({ scale, resource = false }: { scale: TimeScale; resource?: boolean }) {
  return <div className={`${resource ? 'resource-axis' : 'axis'} axis-nodes`} aria-label={resource ? '资源时间刻度' : '时间刻度'}>
    {scale.finishWidth > 0 && <i className="finish-window axis-band" style={{ left: `${scale.finishLeft}%`, width: `${scale.finishWidth}%` }}>{!resource && <b>最后 5 分钟</b>}</i>}
    {scale.majorTicks.map(tick => <i className="axis-major-line" key={`major-line-${tick.offset}`} style={{ left: `${scale.x(tick.offset)}%` }} />)}
    {!resource && scale.minorTicks.map(tick => <i className={`axis-minor-line ${tick.kind}`} key={`minor-line-${tick.offset}`} style={{ left: `${tick.x}%` }} />)}
    {scale.majorTicks.map((tick, index) => <span className={`axis-major-label ${index === 0 ? 'first' : ''} ${index === scale.majorTicks.length - 1 ? 'last' : ''}`} key={`major-label-${tick.offset}`} style={{ left: `${scale.x(tick.offset)}%` }}>{tick.label}</span>)}
    {!resource && scale.minorTicks.map(tick => <span className={`axis-minor-label row-${tick.row} ${tick.kind}`} key={`minor-label-${tick.offset}`} style={{ left: `${tick.x}%` }}>{tick.label}</span>)}
  </div>
}

export function Timeline({ tasks, resources, selectedId, resourceFilter, targetTime, onSelect, onResourceFilterChange }: Props) {
  const [collapsedDishes, setCollapsedDishes] = useState<Set<string>>(new Set())
  const [viewMode, setViewMode] = useState<ViewMode>('nodes')
  const [hoveredTaskId, setHoveredTaskId] = useState<string | null>(null)
  const filteredTasks = useMemo(() => resourceFilter === 'all' ? tasks : tasks.filter(task => task.assigned_resources.includes(resourceFilter)), [resourceFilter, tasks])
  const planEnd = useMemo(() => Math.max(0, ...tasks.map(task => task.end_offset_sec)), [tasks])
  const planStart = useMemo(() => tasks.length ? Math.min(...tasks.map(task => task.start_offset_sec)) : 0, [tasks])
  const windowSize = Math.max(MIN_WINDOW, Math.ceil(planEnd / WINDOW_UNIT) * WINDOW_UNIT)
  const tickStep = TICK_STEPS.find(step => windowSize / step <= MAX_TICKS) ?? TICK_STEPS[TICK_STEPS.length - 1]
  const ticks = Array.from({ length: Math.floor(windowSize / tickStep) + 1 }, (_, index) => index * tickStep)
  const timeScale = useMemo(() => buildTimeScale(tasks, planStart, planEnd, targetTime), [tasks, planStart, planEnd, targetTime])
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const scrollToFinish = useCallback(() => {
    const node = scrollRef.current
    if (node) node.scrollLeft = node.scrollWidth - node.clientWidth
  }, [])
  const resourceTone = useMemo(() => new Map(resources.map(resource => [resource.id, resource.tone])), [resources])
  const dishFinishes = useMemo(() => {
    const finishes = new Map<string, number>()
    tasks.forEach(task => finishes.set(task.dish_id, Math.max(finishes.get(task.dish_id) ?? 0, task.end_offset_sec)))
    return finishes
  }, [tasks])
  const nearFinishCount = useMemo(() => [...dishFinishes.values()].filter(finish => planEnd - finish >= 0 && planEnd - finish <= FINISH_WINDOW_SEC).length, [dishFinishes, planEnd])
  const lanes = useMemo<DishLane[]>(() => {
    const groups = new Map<string, DashboardTask[]>()
    filteredTasks.forEach(task => groups.set(task.dish_id, [...(groups.get(task.dish_id) ?? []), task]))
    return [...groups.entries()]
      .map(([id, laneTasks], index) => ({ id, label: friendlyDishName(id, laneTasks, index), tasks: laneTasks, subrows: packSubrows(laneTasks) }))
      .sort((a, b) => Math.min(...a.tasks.map(task => task.start_offset_sec)) - Math.min(...b.tasks.map(task => task.start_offset_sec)))
  }, [filteredTasks])
  // The point of the node axis is the finish cluster: open on the last few
  // minutes instead of the long advance-preparation run on the left.
  useEffect(() => {
    if (viewMode !== 'nodes') return
    const frame = requestAnimationFrame(scrollToFinish)
    return () => cancelAnimationFrame(frame)
  }, [viewMode, timeScale.minWidth, lanes.length, scrollToFinish])
  const riskyTaskIds = useMemo(() => new Set(lanes.flatMap(lane => {
    const sorted = [...lane.tasks].sort((a, b) => a.start_offset_sec - b.start_offset_sec)
    return sorted.slice(1).filter((task, index) => task.start_offset_sec - sorted[index].end_offset_sec > 0 && task.start_offset_sec - sorted[index].end_offset_sec < 300).map(task => task.task_id)
  })), [lanes])
  const resourceRows = useMemo(() => resources.map(resource => ({ resource, tasks: filteredTasks.filter(task => task.assigned_resources.includes(resource.id)) })).filter(row => row.tasks.length), [filteredTasks, resources])
  const activeTask = tasks.find(task => task.status === 'RUNNING')
  const completedEnd = Math.max(0, ...tasks.filter(task => task.status === 'COMPLETED').map(task => task.end_offset_sec))
  const nowOffset = Math.min(activeTask ? activeTask.start_offset_sec + Math.min((activeTask.end_offset_sec - activeTask.start_offset_sec) * .35, 120) : completedEnd, planEnd)
  const prepEnd = Math.max(0, ...tasks.filter(task => preparationWords.test(task.action)).map(task => task.end_offset_sec))

  return <section className={`timeline-card view-${viewMode}`} style={{ '--timeline-min-width': `${timeScale.minWidth}px` } as CSSProperties}>
    <div className="timeline-legend"><div className="legend-items"><span><i className="legend-dot pending" />待执行</span><span><i className="legend-dot scheduled" />已排期</span><span><i className="legend-dot running" />执行中</span><span><i className="legend-dot delayed" />已延迟</span><span><i className="legend-dot completed" />已完成</span><span><i className="legend-dot exception" />异常</span><span><i className="legend-dot waiting" />等待 / 静置</span><span><i className="legend-dot buffer" />缓冲不足</span></div><div className="legend-actions">{viewMode === 'nodes' && nearFinishCount > 0 && <button type="button" className="finish-summary" onClick={scrollToFinish} title="定位到最后 5 分钟">最后 5 分钟 · {nearFinishCount} 道菜出锅</button>}{viewMode === 'nodes' && <span className="scale-note" title="主轴每 10 分钟一格；格内按任务截止时间单独标注">10 分钟 / 格 · 刻度为真实时间</span>}<div className="view-toggle" role="group" aria-label="视图模式"><button type="button" className={viewMode === 'nodes' ? 'active' : ''} aria-pressed={viewMode === 'nodes'} onClick={() => setViewMode('nodes')}>时间轴</button><button type="button" className={viewMode === 'log' ? 'active' : ''} aria-pressed={viewMode === 'log'} onClick={() => setViewMode('log')}>工序浏览</button></div><div className="timeline-filter"><span>查看</span><select aria-label="按设备查看" value={resourceFilter} onChange={event => onResourceFilterChange?.(event.target.value)}><option value="all">全部设备</option>{resources.map(resource => <option value={resource.id} key={resource.id}>{resource.label.split(' · ')[0]}</option>)}</select></div></div></div>
    {!lanes.length ? <div className="timeline-empty"><strong>暂无可展示的排程</strong><span>当前筛选条件下没有任务，请切换设备或返回排程配置。</span></div> : <div className="timeline-scroll" ref={scrollRef}>
      <div className="timeline-board">
      <div className="timeline-grid-header"><div className="dish-lane-label header-label">菜品线程</div>{viewMode === 'nodes' ? <NodeAxis scale={timeScale} /> : <div className="axis browse-hint"><span>{clockAt(planStart, targetTime, planEnd)} 开始</span><i className="hint-line" aria-hidden="true" /><span>出餐 {clockAt(planEnd, targetTime, planEnd)}</span></div>}</div>
      {lanes.map(lane => {
        const collapsed = collapsedDishes.has(lane.id)
        const toneFor = (task: DashboardTask) => resourceTone.get(task.assigned_resources.find(id => !id.startsWith('operator_')) ?? task.assigned_resources[0]) ?? 'gold'
        const ordered = [...lane.tasks].sort((a, b) => a.start_offset_sec - b.start_offset_sec || a.end_offset_sec - b.end_offset_sec)
        const laneHeight = collapsed ? 58 : viewMode === 'log' ? 72 : Math.max(64, 16 + ordered.length * 28)
        const dishFinish = dishFinishes.get(lane.id) ?? planEnd
        const nearFinish = planEnd - dishFinish >= 0 && planEnd - dishFinish <= FINISH_WINDOW_SEC
        return <div className={`timeline-row dish-lane ${collapsed ? 'collapsed' : ''} ${nearFinish ? 'finish-near' : ''}`} key={lane.id} style={{ '--lane-height': `${laneHeight}px` } as CSSProperties}>
        <button type="button" className="dish-lane-label" aria-expanded={!collapsed} onClick={() => setCollapsedDishes(current => { const next = new Set(current); if (next.has(lane.id)) next.delete(lane.id); else next.add(lane.id); return next })}><span className="dish-thread-dot" /><b><span className="collapse-icon">{collapsed ? '＋' : '−'}</span>{lane.label}</b><small>{lane.tasks.length} 个步骤 · {collapsed ? '点击展开' : '点击收起'}</small>{nearFinish && <em className="lane-finish-badge">出锅 {clockAt(dishFinish, targetTime, planEnd)}</em>}</button>
        <div className={`track ${viewMode === 'log' ? 'browse' : ''}`}>
          {viewMode === 'nodes' ? (
            <>
              {timeScale.finishWidth > 0 && <i className="finish-window track-band" style={{ left: `${timeScale.finishLeft}%`, width: `${timeScale.finishWidth}%` }} />}
              {timeScale.majorTicks.map(tick => <i className="grid-line major" key={`major-${tick.offset}`} style={{ left: `${timeScale.x(tick.offset)}%` }} />)}
              {timeScale.minorTicks.map(tick => <i className={`grid-line minor ${tick.kind}`} key={`minor-${tick.offset}`} style={{ left: `${tick.x}%` }} />)}
              {prepEnd > 0 && <i className="milestone-line prep-milestone" style={{ left: `${timeScale.x(prepEnd)}%` }}><b>备料完成</b></i>}
              {nowOffset > 0 && <i className="now-line" style={{ left: `${timeScale.x(nowOffset)}%` }} />}
              {nearFinish && <i className="lane-finish-marker" style={{ left: `${timeScale.x(dishFinish)}%` }} aria-label={`${lane.label} 出锅 ${clockAt(dishFinish, targetTime, planEnd)}`} />}
              {!collapsed && ordered.map((task, index) => (
                <TaskBlock key={task.task_id} task={task} dishName={lane.label} tone={toneFor(task)} selected={selectedId === task.task_id} viewMode={viewMode} windowSize={windowSize} planEnd={planEnd} targetTime={targetTime} position={{ left: timeScale.x(task.start_offset_sec), width: Math.max(timeScale.x(task.end_offset_sec) - timeScale.x(task.start_offset_sec), 0.12), top: 8 + index * 28, height: 20, totalPx: timeScale.minWidth }} risk={riskyTaskIds.has(task.task_id)} hovered={hoveredTaskId === task.task_id} onHover={setHoveredTaskId} onSelect={() => onSelect(task)} />
              ))}
            </>
          ) : (
            <>
              {!collapsed && ordered.map(task => (
                <TaskBlock key={task.task_id} task={task} dishName={lane.label} tone={toneFor(task)} selected={selectedId === task.task_id} viewMode={viewMode} windowSize={windowSize} planEnd={planEnd} targetTime={targetTime} risk={riskyTaskIds.has(task.task_id)} hovered={hoveredTaskId === task.task_id} onHover={setHoveredTaskId} onSelect={() => onSelect(task)} />
              ))}
            </>
          )}
        </div>
      </div>})}
      {resourceRows.length > 0 && <><div className="resource-section-title"><strong>资源占用</strong><span>检查同一时刻的蒸箱、烤箱、灶具和人手是否冲突</span></div><div className="resource-grid"><div className="resource-label header-label">设备 / 人力</div>{viewMode === 'nodes' ? <NodeAxis scale={timeScale} resource /> : <div className="resource-axis" aria-label="资源时间刻度">{ticks.map(tick => <span key={tick} style={{ left: `${tick / windowSize * 100}%` }}>{clockAt(tick, targetTime, planEnd)}</span>)}{ticks.map(tick => <i className="grid-line" key={tick} style={{ left: `${tick / windowSize * 100}%` }} />)}</div>}{resourceRows.map(({ resource, tasks: rowTasks }) => <div className="resource-row" key={resource.id}><div className="resource-label"><span className={`resource-dot ${resource.tone}`} /><b>{resource.label}</b></div><div className="resource-track">{viewMode === 'nodes' ? <>{timeScale.finishWidth > 0 && <i className="finish-window track-band" style={{ left: `${timeScale.finishLeft}%`, width: `${timeScale.finishWidth}%` }} />}{timeScale.majorTicks.map(tick => <i className="grid-line major" key={tick.offset} style={{ left: `${timeScale.x(tick.offset)}%` }} />)}{timeScale.minorTicks.map(tick => <i className={`grid-line minor ${tick.kind}`} key={tick.offset} style={{ left: `${tick.x}%` }} />)}</> : ticks.slice(1).map(tick => <i className="grid-line" key={tick} style={{ left: `${tick / windowSize * 100}%` }} />)}{rowTasks.map(task => <ResourceBlock key={`${resource.id}-${task.task_id}`} task={task} dishName={friendlyDishName(task.dish_id, rowTasks.filter(item => item.dish_id === task.dish_id), 0)} resource={resource} windowSize={windowSize} targetTime={targetTime} planEnd={planEnd} position={viewMode === 'nodes' ? { left: timeScale.x(task.start_offset_sec), width: timeScale.x(task.end_offset_sec) - timeScale.x(task.start_offset_sec) } : undefined} hovered={hoveredTaskId === task.task_id} onHover={setHoveredTaskId} onSelect={() => onSelect(task)} />)}</div></div>)}</div></>}
      </div>
    </div>}
  </section>
}
