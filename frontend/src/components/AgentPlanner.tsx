import { useEffect, useRef, useState } from 'react'
import { draftToKitchen, interpretAgentMessage } from '../api/agent'
import { ProductApiError } from '../api/product'
import { loadAgentChat, saveAgentChat } from '../lib/persistence'
import type { AgentPlanResponse, KitchenConfig, RecipeSummary } from '../types/product'

interface Message { role: 'agent' | 'user'; text: string }
interface Props { step: 'recipes' | 'confirm'; catalog: RecipeSummary[]; loading: boolean; modelReady: boolean; offlineDemo: boolean; onOpenSettings: () => void; onBack: () => void; onConfirm: (ids: string[], kitchen: KitchenConfig) => Promise<void> }
const example = '晚上六点半开饭，我一个人，做苹果芒果派、香烤排骨和麻辣对虾，有一个灶眼、一个蒸箱、一个烤箱、一个冰箱、一个洗碗机、一个烟机、一个净水机。'
const greeting: Message = { role: 'agent', text: '你好，我是灶序。你可以问我菜谱库里有什么，也可以直接告诉我今天想吃什么，我会边聊边帮你把计划补齐。' }

export default function AgentPlanner({ step, catalog, loading, modelReady, offlineDemo, onOpenSettings, onBack, onConfirm }: Props) {
  const [savedChat] = useState(() => loadAgentChat())
  const [input, setInput] = useState(savedChat?.input ?? '')
  const [messages, setMessages] = useState<Message[]>(savedChat?.messages ?? [greeting])
  const [result, setResult] = useState<AgentPlanResponse | null>(savedChat?.result ?? null)
  const [busy, setBusy] = useState(false)
  const [chatOpen, setChatOpen] = useState(false)
  const [requirementsOpen, setRequirementsOpen] = useState(false)
  const messageListRef = useRef<HTMLDivElement>(null)
  const chatScrollRef = useRef<HTMLDivElement>(null)
  const composerRef = useRef<HTMLTextAreaElement>(null)
  useEffect(() => {
    const list = messageListRef.current
    if (list) list.scrollTop = list.scrollHeight
    const scroll = chatScrollRef.current
    if (scroll) scroll.scrollTop = scroll.scrollHeight
  }, [messages, busy, chatOpen])
  useEffect(() => {
    if (!chatOpen) return
    const timer = window.setTimeout(() => composerRef.current?.focus(), 0)
    return () => window.clearTimeout(timer)
  }, [chatOpen])
  useEffect(() => {
    saveAgentChat({ messages, result, input })
  }, [messages, result, input])
  async function send(text = input) {
    const message = text.trim(); if (!message || busy || !modelReady) return
    setMessages(current => [...current, { role: 'user', text: message }]); setInput(''); setBusy(true)
    try {
      const context = result ? {
        ...result.draft,
        unmatched_recipe_names: result.unmatched_recipe_names,
        last_reply: result.reply,
        recent_messages: [...messages.slice(-5), { role: 'user' as const, text: message }],
      } : undefined
      const next = await interpretAgentMessage(message, catalog, context)
      setResult(next); setMessages(current => [...current, { role: 'agent', text: next.reply }])
    }
    catch (error) {
      const reason = error instanceof ProductApiError
        ? error.message
        : error instanceof DOMException && error.name === 'AbortError'
          ? '智能服务等待超时，请稍后重试'
          : '连接智能服务失败，请检查网络和后端状态'
      const contextNote = result ? '已保留之前确认的菜单和厨房条件' : '本轮未完成理解'
      setMessages(current => [...current, {
        role: 'agent', text: `${reason}。${contextNote}，请重新发送这句话。`,
      }])
    }
    finally { setBusy(false) }
  }
  const draft = result?.draft
  const hasPlanningDetails = Boolean(draft && (draft.recipes.length || draft.target_time || draft.operator_count || Object.keys(draft.devices).length))
  const userTurns = messages.filter(message => message.role === 'user').length
  async function confirmFromRequirements() {
    if (!draft || loading || !result?.ready_to_confirm) return
    setRequirementsOpen(false)
    await onConfirm(draft.recipes.map(item => item.recipe_id), draftToKitchen(draft))
  }

  const notice = <div className={`agent-model-notice ${modelReady ? 'ready' : ''}`}><span aria-hidden="true">✦</span><div><b>如果使用此功能，请先到右上角的设置配置大模型哦！</b><small>{modelReady ? '大模型已经连接，可以开始对话。' : offlineDemo ? '当前是离线演示模式，请使用 HTTP 模式启动后再配置。' : '配置并测试成功后，智能对话才会启用。'}</small></div>{!modelReady && <button type="button" onClick={onOpenSettings}>去设置</button>}</div>
  const messageList = <>
    {messages.map((message, index) => <div key={index} className={`agent-message ${message.role}`}><span>{message.role === 'agent' ? '灶序' : '你'}</span><p>{message.text}</p></div>)}
    {busy && <div className="agent-message agent-thinking" role="status" aria-label="灶序正在思考"><span>灶序</span><p><span className="thinking-copy">正在理解你的需求</span><span className="thinking-dots" aria-hidden="true"><i /><i /><i /></span></p></div>}
  </>
  const examplePrompt = messages.length === 1 && <button className="example-prompt" disabled={!modelReady} onClick={() => void send(example)}>试试示例：{example}</button>
  const composer = <form className="agent-composer" onSubmit={event => { event.preventDefault(); void send() }}><textarea ref={composerRef} aria-label="告诉智能助手你的做饭需求" disabled={!modelReady} value={input} onChange={event => setInput(event.target.value)} placeholder="例如：今晚 6:30 开饭，做三道菜……" /><button disabled={!modelReady || !input.trim() || busy}>{busy ? '理解中' : '发送 ↑'}</button></form>
  const summary = <>
    <div className="understanding-grid"><div><span>开饭时间</span><b>{draft?.target_time ?? '待补充'}</b></div><div><span>做饭人数</span><b>{draft?.operator_count ? `${draft.operator_count} 人` : '待补充'}</b></div><div className="wide"><span>菜单</span><b>{draft?.recipes.length ? draft.recipes.map(item => item.name).join('、') : '待补充 3～5 道菜'}</b></div><div className="wide"><span>厨房设备</span><b>灶眼 {draft?.devices.stove_count ?? '？'} · 蒸箱 {draft?.devices.steamer_count ?? '？'} · 烤箱 {draft?.devices.oven_count ?? '？'} · 冰箱 {draft?.devices.refrigerator_count ?? '？'} · 洗碗机 {draft?.devices.dishwasher_count ?? '？'} · 烟机 {draft?.devices.range_hood_count ?? '？'} · 净水机 {draft?.devices.water_purifier_count ?? '？'}</b></div></div>
    <div className="tool-trace">{result?.tool_trace.map(item => <div className={item.status} key={item.name}><span>{item.status === 'completed' ? '✓' : '·'}</span>{item.label}</div>)}</div>
  </>
  const emptyState = <div className="agent-empty"><b>Agent 智能规划只做两件事</b><ol><li>通过对话收集菜单、时间、人数和厨房条件</li><li>请你确认信息，再进入公共的菜谱步骤确认</li></ol></div>

  if (step === 'recipes') {
    return <section className="agent-workspace">
      <div className="agent-chat-card">
        <div className="agent-card-head"><button className="text-back" onClick={onBack}>← 选择其他方式</button><span><i /> 智能规划在线</span></div>
        {notice}
        <div ref={messageListRef} className="agent-messages" aria-live="polite">{messageList}</div>
        {examplePrompt}
        {composer}
      </div>
      <aside className="agent-understanding">
        <p className="eyebrow">需求收集与确认</p><h2>{hasPlanningDetails ? '请确认我理解得对不对' : '先说说你的做饭需求'}</h2>
        {!result || !hasPlanningDetails ? emptyState : <>
          {summary}
          {result.intent === 'create_schedule' && result.missing_fields.length > 0 && <p className="agent-missing">还需要补充信息，请直接在左侧继续回答。</p>}
          <button className="primary wide" disabled={!result.ready_to_confirm || loading} onClick={() => draft && void onConfirm(draft.recipes.map(item => item.recipe_id), draftToKitchen(draft))}>{loading ? '正在解析菜谱…' : '进入菜谱步骤确认 →'}</button>
        </>}
      </aside>
    </section>
  }

  return <>
    <div className="agent-bar">
      <button className="text-back" onClick={onBack}>← 选择其他方式</button>
      <span className="agent-bar-status"><i /> 智能规划在线</span>
      <div className="agent-bar-actions">
        <button type="button" className="agent-chip" onClick={() => setChatOpen(true)}>{userTurns ? '回顾聊天' : '开始对话'}{userTurns > 0 && <b>{userTurns}</b>}</button>
        <button type="button" className="agent-chip" onClick={() => setRequirementsOpen(true)}>需求确认{hasPlanningDetails && <i className="agent-chip-dot" aria-hidden="true" />}</button>
      </div>
    </div>

    {chatOpen && <div className="dialog-backdrop" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget) setChatOpen(false) }}>
      <section className="model-dialog agent-chat-dialog" role="dialog" aria-modal="true" aria-label="和灶序对话">
        <div className="dialog-heading">
          <div><p className="eyebrow">回顾聊天</p><h2>和灶序对话</h2><p>可以继续补充或修改菜单、时间、人数和厨房条件。</p></div>
          <button type="button" className="icon-button" aria-label="关闭聊天" onClick={() => setChatOpen(false)}>×</button>
        </div>
        <div ref={chatScrollRef} className="dialog-scroll-area agent-chat-scroll">
          {notice}
          <div className="agent-messages" aria-live="polite">{messageList}</div>
          {examplePrompt}
        </div>
        {composer}
      </section>
    </div>}

    {requirementsOpen && <div className="dialog-backdrop" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget) setRequirementsOpen(false) }}>
      <section className="model-dialog agent-req-dialog" role="dialog" aria-modal="true" aria-label="需求收集与确认">
        <div className="dialog-heading">
          <div><p className="eyebrow">需求收集与确认</p><h2>{hasPlanningDetails ? '请确认我理解得对不对' : '先说说你的做饭需求'}</h2></div>
          <button type="button" className="icon-button" aria-label="关闭需求确认" onClick={() => setRequirementsOpen(false)}>×</button>
        </div>
        <div className="dialog-scroll-area">
          {!result || !hasPlanningDetails ? emptyState : <>
            {summary}
            {result.intent === 'create_schedule' && result.missing_fields.length > 0 && <p className="agent-missing">还需要补充信息，请继续在「回顾聊天」里说明。</p>}
          </>}
        </div>
        <div className="dialog-actions"><button type="button" className="primary" disabled={!result?.ready_to_confirm || loading} onClick={() => void confirmFromRequirements()}>{loading ? '正在解析菜谱…' : '进入菜谱步骤确认 →'}</button></div>
      </section>
    </div>}
  </>
}
