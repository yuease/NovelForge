import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import { ArrowDown, BookOpenCheck, FileSearch, GitCompareArrows, RotateCcw, Send, Sparkles, WandSparkles, Wrench, X } from 'lucide-react'
import { api, ApiError, REVISION_DISPATCHED, REVISION_STATE_CHANGED } from '../lib/api'
import type { EditorEvidence, EditorPendingFailure, EditorPlan, EditorRecoveryPlan, EditorSession } from '../lib/api'
import { cn } from '../lib/cn'
import { messageOf } from '../lib/format'
import { EASE_EXIT, EASE_OUT, SPRING_SHEET } from '../lib/motion'
import type { EditorModelSelection, RevisionRun } from '../lib/types'
import { Alert, Button, IconButton, Thinking } from '../components/ui'
import { useModelCatalog } from '../components/model/ModelPicker'
import EditorModelMenu from './EditorModelMenu'

const EditorReplyMarkdown = lazy(() => import('./EditorReplyMarkdown'))

type Tracking = { id: string; from: number | null; run: RevisionRun }
const starters = [
  { icon: BookOpenCheck, label: '点评这份评估', prompt: '帮我核对一下这份评估报告：结合原文看看哪些是真问题、哪些是评估模型误判或吹毛求疵，最值得先改什么？' },
  { icon: GitCompareArrows, label: '验收这轮修订', prompt: '帮我深查一下这轮修订的效果：核对改后的大改动章节和未解决的问题，告诉我改得怎么样、有没有必要再修或重评？' },
  { icon: WandSparkles, label: '全书定向修改', prompt: '请帮我全书排查，把' },
]
const busyStatus = ['running', 'pausing']
const terminalTrackingStatus = new Set<string>(['archived', 'applied'])
const DISMISSED_FAILURE_PREFIX = 'novel_forge_editor_dismissed_failure:'

type DismissedFailure = { key: string; revisionId: string; occurredAtMs: number | null }

const realEventId = (id?: string | null) => (id && id !== 'legacy' ? id : null)

const parseIsoMs = (value?: string | null) => {
  if (!value) return null
  const ms = Date.parse(value)
  return Number.isNaN(ms) ? null : ms
}

const compareTimestamps = (a?: string | null, b?: string | null): number | null => {
  const ams = parseIsoMs(a)
  const bms = parseIsoMs(b)
  if (ams === null || bms === null) return null
  return ams === bms ? 0 : ams > bms ? 1 : -1
}

const failureKeyOf = (failure: EditorPendingFailure | null | undefined) => {
  if (!failure) return null
  const eventId = realEventId(failure.eventId)
  if (eventId) return `${failure.revisionId}|${eventId}`
  return `${failure.revisionId}|legacy|${failure.stage}|${failure.occurredAt ?? ''}|${failure.message}`
}

const failureKeyOfRun = (run: RevisionRun) => {
  const eventId = realEventId(run.failureEvent)
  if (eventId) return `${run.id}|${eventId}`
  return `${run.id}|legacy|${run.stage}|${run.updatedAt ?? ''}|${run.error || '修订发生中断。'}`
}

const isFailureDismissed = (
  dismissed: DismissedFailure | null,
  key: string | null,
  revisionId: string,
  occurredAt?: string | null,
) => {
  if (!dismissed || !key) return false
  if (dismissed.key === key) return true
  if (dismissed.revisionId === revisionId && dismissed.occurredAtMs !== null) {
    const currentMs = parseIsoMs(occurredAt)
    if (currentMs !== null && currentMs < dismissed.occurredAtMs) return true
  }
  return false
}

const readDismissedFailure = (jobId: string): DismissedFailure | null => {
  try {
    const raw = sessionStorage.getItem(DISMISSED_FAILURE_PREFIX + jobId)
    if (!raw) return null
    if (raw.startsWith('{')) {
      const parsed = JSON.parse(raw) as Partial<DismissedFailure>
      if (typeof parsed.key === 'string') {
        return {
          key: parsed.key,
          revisionId: typeof parsed.revisionId === 'string' ? parsed.revisionId : '',
          occurredAtMs: typeof parsed.occurredAtMs === 'number' ? parsed.occurredAtMs : null,
        }
      }
    }
    return { key: raw, revisionId: '', occurredAtMs: null }
  } catch { return null }
}

const writeDismissedFailure = (jobId: string, value: DismissedFailure | null) => {
  try {
    if (value) sessionStorage.setItem(DISMISSED_FAILURE_PREFIX + jobId, JSON.stringify(value))
    else sessionStorage.removeItem(DISMISSED_FAILURE_PREFIX + jobId)
  } catch { /* ignore */ }
}
const labels: Record<string, string> = {
  chapter: '章', chapterNumber: '章', claimedChapter: '报告列的章', priority: '重要程度', quote: '引文',
  impact: '影响', problem: '问题', suggestion: '建议', reason: '理由', decision: '处理方式', chapters: '涉及章节',
  candidateEvidence: '候选稿证据', evidence: '依据', status: '状态', before: '旧口径', after: '新口径',
  label: '名称', entries: '记录', origin: '来源', affectedChapters: '影响章节', openingCents: '期初金额（分）',
  deltaCents: '变动金额（分）', balanceCents: '余额（分）',
}

function EvidenceValue({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === '') return null
  if (typeof value === 'boolean') return <>{value ? '是' : '否'}</>
  if (typeof value !== 'object') return <span className="whitespace-pre-wrap break-words">{String(value)}</span>
  if (Array.isArray(value)) {
    return value.every((v) => typeof v === 'number' || typeof v === 'string')
      ? <>{value.join('、')}</>
      : <ul className="ml-3 grid gap-2.5">{value.map((entry, i) => <li key={i} className="border-l border-line pl-3"><EvidenceValue value={entry} /></li>)}</ul>
  }
  return <dl className="grid gap-1">{Object.entries(value as Record<string, unknown>)
    .filter(([, item]) => item !== null && item !== '' && item !== undefined && (!Array.isArray(item) || item.length))
    .map(([key, item]) => <div key={key}>
      <dt className="inline font-medium text-ink">{labels[key] ?? key} · </dt><dd className="inline"><EvidenceValue value={item} /></dd>
    </div>)}</dl>
}

function ReplyWithEvidence({ turnId, reply, entries }: { turnId: number; reply: string; entries: EditorEvidence[] }) {
  const prefix = 'editor-evidence-' + turnId + '-'
  const section = useRef<HTMLDetailsElement>(null)
  const [focusedEvidence, setFocusedEvidence] = useState<string | null>(null)
  const jump = (id: string) => {
    const outer = section.current
    const target = document.getElementById(prefix + id)
    if (!outer || !(target instanceof HTMLDetailsElement) || !outer.contains(target)) return
    outer.open = true
    target.open = true
    setFocusedEvidence(id)
    target.querySelector('summary')?.focus({ preventScroll: true })
    const viewport = target.closest<HTMLDivElement>('[data-editor-scroll]')
    if (viewport) {
      const top = viewport.scrollTop + target.getBoundingClientRect().top - viewport.getBoundingClientRect().top - 12
      viewport.scrollTo({ top, behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' })
    }
  }

  return <>
    <Suspense fallback={<p className="whitespace-pre-wrap break-words text-body text-ink">{reply}</p>}>
      <EditorReplyMarkdown evidencePrefix={prefix} reply={reply} evidenceIds={entries.map((entry) => entry.id)} onEvidence={jump} />
    </Suspense>
    {entries.length > 0 && <details ref={section} className="mt-3 border-t border-line pt-2.5">
      <summary className="cursor-pointer text-caption font-medium text-primary">查看核对依据（{entries.length}）</summary>
      <ul className="mt-3 grid gap-2.5">{entries.map((entry) => <li key={entry.id}>
        <details id={prefix + entry.id.toUpperCase()}
          className={cn('rounded-md border px-3 py-2 transition-colors duration-[160ms]', focusedEvidence === entry.id.toUpperCase() ? 'border-primary/55 bg-primary/5' : 'border-line')}>
          <summary className="cursor-pointer break-words text-caption font-medium text-body">{entry.id} · {entry.label}</summary>
          <div className="mt-2 max-h-72 overflow-y-auto text-caption leading-relaxed text-body"><EvidenceValue value={entry.data} /></div>
        </details>
      </li>)}</ul>
    </details>}
  </>
}

function ChapterSummary({ chapters }: { chapters: number[] }) {
  if (chapters.length <= 12) return <>第 {chapters.join('、')} 章（共 {chapters.length} 章）</>
  return <details className="inline">
    <summary className="inline cursor-pointer text-primary">共 {chapters.length} 章（第 {chapters.slice(0, 6).join('、')}… 章，点开查看全部）</summary>
    <p className="mt-1 break-words text-caption text-body">第 {chapters.join('、')} 章</p>
  </details>
}

function Proposal({ plan, enabled, expired, pending, onConfirm }: {
  plan: EditorPlan; enabled: boolean; expired?: boolean; pending: boolean; onConfirm: (plan: EditorPlan) => void
}) {
  const targeted = plan.mode === 'targeted'
  return (
    <motion.section
      initial={{ opacity: 0, y: 5 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.2, ease: EASE_OUT }}
      className="mt-3 rounded-lg border border-line bg-primary/5 p-3.5"
    >
      <h3 className="mb-2 flex items-center gap-2 text-body font-medium text-ink">
        <FileSearch className="size-4 text-primary" />{targeted ? '全书定向修改提案（先出候选稿）' : '候选稿返修提案'}
      </h3>
      <dl className="grid gap-2 text-caption text-body">
        <div><dt className="inline font-medium">要改 </dt><dd className="inline"><ChapterSummary chapters={plan.chapters} /></dd></div>
        {plan.reviewChapters.length > 0 && <div><dt className="inline font-medium">一起复核 </dt><dd className="inline"><ChapterSummary chapters={plan.reviewChapters} /></dd></div>}
        <div><dt className="font-medium">怎么改</dt><dd className="mt-0.5 whitespace-pre-wrap break-words">{plan.note}</dd></div>
        {plan.amendment && <div>
          <dt className="font-medium">同时更新全书统一口径</dt>
          <dd className="mt-0.5 break-words">{plan.amendment.before} → {plan.amendment.after}</dd>
          <dd className="mt-0.5 break-words text-muted">依据 · {plan.amendment.evidence}</dd>
        </div>}
      </dl>
      {enabled ? <div className="mt-3">
        <Button variant="primary" loading={pending} disabled={pending} onClick={() => onConfirm(plan)}>
          {targeted ? '确认并生成候选稿' : '确认并开始返修'}
        </Button>
        <p className="mt-1.5 text-caption text-muted">修改结果会先保存为独立候选稿，不会直接覆盖正文，采纳仍由你确认。</p>
      </div> : expired ? (
        <p className="mt-3 text-caption text-muted">此提案已过期，可让总编结合最新正文重新拟定。</p>
      ) : null}
    </motion.section>
  )
}

function RecoveryProposal({ plan, enabled, expired, pending, onConfirm }: {
  plan: EditorRecoveryPlan; enabled: boolean; expired?: boolean; pending: boolean; onConfirm: (plan: EditorRecoveryPlan) => void
}) {
  return (
    <motion.section
      initial={{ opacity: 0, y: 5 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.2, ease: EASE_OUT }}
      className="mt-3 rounded-lg border border-warning/30 bg-warning-soft p-3.5"
    >
      <h3 className="mb-2 flex items-center gap-2 text-body font-medium text-ink">
        <RotateCcw className="size-4 text-primary" />断点恢复方案（待你确认）
      </h3>
      <dl className="grid gap-2 text-caption text-body">
        <div><dt className="inline font-medium">恢复阶段 </dt><dd className="inline">{plan.stageLabel}</dd></div>
        <div><dt className="font-medium">纠错指令</dt><dd className="mt-0.5 whitespace-pre-wrap break-words">{plan.note}</dd></div>
      </dl>
      {enabled ? <div className="mt-3">
        <Button variant="primary" loading={pending} disabled={pending} onClick={() => onConfirm(plan)}>确认并恢复断点</Button>
        <p className="mt-1.5 text-caption text-muted">点击后将带着这条纠错指令从当前断点继续，已保存批次会自动复用。</p>
      </div> : expired ? (
        <p className="mt-3 text-caption text-muted">此恢复方案已过期，可点击重新排查断点获取最新方案。</p>
      ) : null}
    </motion.section>
  )
}

export default function EditorDesk({
  open, onClose, jobId, title, width, onWidthChange, onResizingChange, focusFailureTick = 0, onConsumeFocusFailure,
}: {
  open: boolean
  onClose: () => void
  jobId: string
  title: string
  width?: number | null
  onWidthChange?: (next: number | null) => void
  onResizingChange?: (resizing: boolean) => void
  focusFailureTick?: number
  onConsumeFocusFailure?: () => void
}) {
  const [resizing, setResizing] = useState(false)

  /* 1:1 direct-manipulation pointer drag-resize on desktop wide screens */
  const startResize = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!onWidthChange) return
    event.preventDefault()
    setResizing(true)
    onResizingChange?.(true)
    const clamp = (raw: number) => Math.max(340, Math.min(Math.min(640, window.innerWidth - 360), Math.round(raw)))
    const move = (e: PointerEvent) => onWidthChange(clamp(window.innerWidth - e.clientX))
    const end = () => {
      setResizing(false)
      onResizingChange?.(false)
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', end)
      window.removeEventListener('pointercancel', end)
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', end)
    window.addEventListener('pointercancel', end)
  }

  return (
    <AnimatePresence>
      {open && (
        <>
          <motion.button
            key="editor-scrim"
            type="button"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1, transition: { duration: 0.18, ease: EASE_OUT } }}
            exit={{ opacity: 0, transition: { duration: 0.14, ease: EASE_EXIT } }}
            className="fixed inset-x-0 bottom-0 top-16 z-40 bg-black/26 backdrop-blur-[1.5px] min-[1200px]:hidden"
            aria-label="关闭总编面板"
            onClick={onClose}
          />
          <motion.aside
            key="editor-panel"
            id="chief-editor-panel"
            aria-label="总编对话"
            initial={{ x: '100%' }}
            animate={{ x: 0, transition: SPRING_SHEET }}
            exit={{ x: '100%', transition: { duration: 0.2, ease: EASE_EXIT } }}
            className="fixed bottom-0 right-0 top-16 z-[45] flex w-full max-w-[var(--editor-width)] flex-col border-l border-line bg-surface shadow-float"
            onKeyDown={(event) => { if (event.key === 'Escape') { event.stopPropagation(); onClose() } }}
          >
            {/* 1:1 follow drag-resize edge handle on desktop wide screens */}
            {onWidthChange && (
              <div
                role="separator"
                tabIndex={0}
                aria-orientation="vertical"
                aria-label="拖拽调整总编面板宽度（双击恢复默认）"
                title="拖拽调整宽度 · 双击恢复默认"
                onPointerDown={startResize}
                onDoubleClick={() => onWidthChange(null)}
                onKeyDown={(e) => {
                  const base = width ?? 420
                  if (e.key === 'ArrowLeft') { e.preventDefault(); onWidthChange(Math.min(640, base + 24)) }
                  else if (e.key === 'ArrowRight') { e.preventDefault(); onWidthChange(Math.max(340, base - 24)) }
                }}
                className="group absolute inset-y-0 -left-1.5 z-10 hidden w-3 cursor-col-resize items-center justify-center min-[1200px]:flex"
              >
                <span className={cn(
                  'h-12 w-1 rounded-full transition-[background-color,height,opacity] duration-[160ms] ease-[var(--ease-standard)]',
                  resizing ? 'h-20 bg-primary opacity-100' : 'bg-line-strong/0 opacity-0 group-hover:bg-primary/50 group-hover:opacity-100 group-focus-visible:bg-primary group-focus-visible:opacity-100',
                )} />
              </div>
            )}
            <EditorDeskContent key={jobId} open={open} onClose={onClose} jobId={jobId} title={title} focusFailureTick={focusFailureTick} onConsumeFocusFailure={onConsumeFocusFailure} />
          </motion.aside>
        </>
      )}
    </AnimatePresence>
  )
}

function EditorDeskContent({
  open, onClose, jobId, title, focusFailureTick, onConsumeFocusFailure,
}: {
  open: boolean
  onClose: () => void
  jobId: string
  title: string
  focusFailureTick: number
  onConsumeFocusFailure?: () => void
}) {
  const [session, setSession] = useState<EditorSession | null>(null)
  const [input, setInput] = useState('')
  const [switchingModel, setSwitchingModel] = useState(false)
  const [asking, setAsking] = useState('')
  const [liveStatus, setLiveStatus] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [modelError, setModelError] = useState<string | undefined>()
  const [tracking, setTracking] = useState<Tracking | null>(null)
  const [dismissedFailure, setDismissedFailure] = useState<DismissedFailure | null>(() => readDismissedFailure(jobId))
  const [hasUnread, setHasUnread] = useState(false)
  const scroll = useRef<HTMLDivElement>(null)
  const nearBottom = useRef(true)
  const prevLastId = useRef<number | undefined>(undefined)
  const composer = useRef<HTMLTextAreaElement>(null)
  const retry = useRef<{ question: string; id: string } | null>(null)
  const trackingRef = useRef<Tracking | null>(null)
  const trackingReqSeq = useRef(0)
  const trackingAppliedSeq = useRef(0)
  const pendingFailureKeyRef = useRef<string | null>(null)
  const pendingFailureRevIdRef = useRef<string | null>(null)
  const diagnosedFloorRef = useRef<{ revisionId: string; occurredAtMs: number | null; key: string } | null>(null)
  const mountedRef = useRef(true)
  const openRef = useRef(open)
  const askingRef = useRef(asking)
  const switchingModelRef = useRef(switchingModel)
  const sessionRefreshingRef = useRef(false)
  const sessionPendingRefreshRef = useRef(false)
  const sessionWriteEpochRef = useRef(0)
  const syncTrackingRef = useRef<(targetId: string) => Promise<void>>(async () => {})
  trackingRef.current = tracking
  openRef.current = open
  askingRef.current = asking
  switchingModelRef.current = switchingModel

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const updateTracking = useCallback((next: Tracking | null) => {
    const barrier = ++trackingReqSeq.current
    trackingAppliedSeq.current = barrier
    setTracking(next)
  }, [])

  const runSessionRefresh = useCallback(async () => {
    if (!mountedRef.current || !openRef.current || switchingModelRef.current) return
    if (sessionRefreshingRef.current) {
      sessionPendingRefreshRef.current = true
      return
    }
    sessionRefreshingRef.current = true
    const startEpoch = sessionWriteEpochRef.current
    try {
      const value = await api.editorSession(jobId)
      if (!mountedRef.current || !openRef.current || switchingModelRef.current) return
      if (sessionWriteEpochRef.current !== startEpoch) {
        sessionPendingRefreshRef.current = true
        return
      }
      if (askingRef.current) {
        setLiveStatus(value.statusMessage ?? null)
        return
      }
      setLiveStatus(value.statusMessage ?? null)
      setSession((old) => {
        const floor = diagnosedFloorRef.current
        const incomingFailure = value.pendingFailure ?? null
        let nextFailure = incomingFailure
        if (floor && incomingFailure && incomingFailure.revisionId === floor.revisionId) {
          const incomingKey = failureKeyOf(incomingFailure)
          const incomingMs = parseIsoMs(incomingFailure.occurredAt)
          if (incomingKey !== floor.key && floor.occurredAtMs !== null && incomingMs !== null && incomingMs < floor.occurredAtMs) {
            nextFailure = old?.pendingFailure && failureKeyOf(old.pendingFailure) === floor.key ? old.pendingFailure : null
          } else if (incomingKey === floor.key || (floor.occurredAtMs !== null && incomingMs !== null && incomingMs >= floor.occurredAtMs)) {
            diagnosedFloorRef.current = null
          }
        } else if (floor && !incomingFailure) {
          diagnosedFloorRef.current = null
        }
        const normalized = nextFailure === value.pendingFailure ? value : { ...value, pendingFailure: nextFailure }
        if (!old?.turns.length || !normalized.turns.length) {
          if (old?.turns.length && !normalized.turns.length) return { ...normalized, turns: old.turns, hasOlder: old.hasOlder }
          return normalized
        }
        const firstId = normalized.turns[0].id
        const lastId = normalized.turns[normalized.turns.length - 1].id
        const earlier = old.turns.filter((turn) => turn.id < firstId)
        const newer = old.turns.filter((turn) => turn.id > lastId)
        return {
          ...normalized,
          turns: [...earlier, ...normalized.turns, ...newer],
          hasOlder: earlier.length ? old.hasOlder : normalized.hasOlder,
        }
      })
      const activeTracking = trackingRef.current
      if (activeTracking && value.pendingFailure && activeTracking.id === value.pendingFailure.revisionId
        && (activeTracking.run.status !== 'error'
          || failureKeyOfRun(activeTracking.run) !== failureKeyOf(value.pendingFailure))) {
        void syncTrackingRef.current(activeTracking.id)
      }
    } catch (err) {
      if (mountedRef.current && openRef.current && !askingRef.current) {
        setError(messageOf(err, '无法载入这本书的会话。'))
      }
    } finally {
      sessionRefreshingRef.current = false
      if (sessionPendingRefreshRef.current && mountedRef.current && openRef.current && !switchingModelRef.current) {
        sessionPendingRefreshRef.current = false
        void runSessionRefresh()
      }
    }
  }, [jobId])

  const syncTracking = useCallback(async (targetId: string) => {
    const seq = ++trackingReqSeq.current
    try {
      const { revision } = await api.getRevision(jobId)
      if (!mountedRef.current || seq < trackingAppliedSeq.current) return
      trackingAppliedSeq.current = seq
      if (!revision || revision.id !== targetId || terminalTrackingStatus.has(revision.status)) {
        setTracking((old) => old?.id === targetId ? null : old)
        if (revision && revision.id === targetId && pendingFailureRevIdRef.current === targetId) {
          sessionWriteEpochRef.current += 1
          setSession((old) => old && old.pendingFailure?.revisionId === targetId ? { ...old, pendingFailure: null } : old)
        }
      } else {
        setTracking((old) => old?.id === targetId ? { ...old, run: revision } : old)
        if (revision.status !== 'error') {
          if (pendingFailureRevIdRef.current === targetId) {
            sessionWriteEpochRef.current += 1
            setSession((old) => old && old.pendingFailure?.revisionId === targetId ? { ...old, pendingFailure: null } : old)
          }
        } else if (pendingFailureKeyRef.current !== failureKeyOfRun(revision)) {
          void runSessionRefresh()
        }
      }
    } catch {
      // ignore transient network errors
    }
  }, [jobId, runSessionRefresh])
  syncTrackingRef.current = syncTracking
  const { catalog, loading } = useModelCatalog()
  const usingSiwc = session?.model?.provider === 'openai-siwc'
  const siwc = catalog?.providers.find((provider) => provider.providerId === 'openai-siwc')
  const canSend = Boolean(session?.model?.model && catalog?.providers.some((provider) =>
    provider.configured && provider.providerId === session.model?.provider &&
    (!usingSiwc || (provider.profileId === session.model.siwcProfileId && provider.models.includes(session.model.model)))))
  const signInRequired = ['SIWC_LOGIN_REQUIRED', 'SIWC_PERMISSION_REQUIRED', 'SIWC_DISABLED'].includes(modelError || '')
  const usageLimited = ['SIWC_USAGE_LIMIT', 'SIWC_RATE_LIMIT'].includes(modelError || '')
  const manageSiwc = () => { onClose(); window.location.hash = '/models?provider=openai-siwc' }
  const receiving = Boolean(tracking && busyStatus.includes(tracking.run.status))
  const hasNewCandidate = Boolean(
    tracking && !receiving && (tracking.run.status === 'ready' || tracking.run.status === 'needs_review')
    && tracking.run.hasCandidate && tracking.run.candidateTurn !== tracking.from,
  )

  useEffect(() => {
    if (!open || switchingModel) return
    let cancelled = false
    let timer: number | undefined
    const scheduleNext = () => {
      timer = window.setTimeout(async () => {
        await runSessionRefresh()
        if (!cancelled) scheduleNext()
      }, askingRef.current ? 1600 : 3000)
    }
    const start = async () => {
      if (!askingRef.current) await runSessionRefresh()
      if (!cancelled) scheduleNext()
    }
    void start()
    return () => {
      cancelled = true
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [open, switchingModel, runSessionRefresh])

  const last = session?.turns[session.turns.length - 1]
  const lastAuthorTurn = session?.turns.filter((turn) => turn.answer.source !== 'revision-failure').pop()
  const lastFailureTurn = session?.turns.filter((turn) => turn.answer.source === 'revision-failure').pop()
  const pendingFailure = session?.pendingFailure ?? null
  const pendingFailureKey = failureKeyOf(pendingFailure)
  pendingFailureKeyRef.current = pendingFailureKey
  pendingFailureRevIdRef.current = pendingFailure?.revisionId ?? null
  const pendingFailureDismissed = Boolean(
    pendingFailure && isFailureDismissed(dismissedFailure, pendingFailureKey, pendingFailure.revisionId, pendingFailure.occurredAt),
  )
  const trackingFailureKey = tracking && tracking.run.status === 'error' ? failureKeyOfRun(tracking.run) : null
  const trackingMatchesPendingFailure = Boolean(
    tracking && pendingFailure && tracking.id === pendingFailure.revisionId
    && tracking.run.status === 'error' && trackingFailureKey === pendingFailureKey,
  )
  const sameRunDiffError = Boolean(
    tracking && pendingFailure && tracking.id === pendingFailure.revisionId
    && tracking.run.status === 'error' && trackingFailureKey !== pendingFailureKey,
  )
  const sameRunOrder = sameRunDiffError
    ? compareTimestamps(tracking?.run.updatedAt, pendingFailure?.occurredAt)
    : null
  const trackingErrorIsNewer = Boolean(sameRunDiffError && sameRunOrder !== null && sameRunOrder > 0)
  const pendingFailureIsNewer = Boolean(sameRunDiffError && sameRunOrder !== null && sameRunOrder < 0)
  const sameRunConflictUnordered = Boolean(sameRunDiffError && (sameRunOrder === null || sameRunOrder === 0))
  const diagnosedCurrentFailure = Boolean(
    pendingFailure && pendingFailure.eventId
    && lastFailureTurn && lastFailureTurn.answer.revisionId === pendingFailure.revisionId
    && lastFailureTurn.answer.failureEvent === pendingFailure.eventId
    && !sameRunDiffError,
  )
  const latestTurnCoversFailure = Boolean(diagnosedCurrentFailure && last && lastFailureTurn && last.id === lastFailureTurn.id)
  const showPendingFailure = Boolean(
    pendingFailure && !pendingFailureDismissed && !latestTurnCoversFailure && !trackingErrorIsNewer,
  )
  const trackingSupersededByPendingFailure = Boolean(
    tracking && pendingFailure && tracking.id === pendingFailure.revisionId
    && ((showPendingFailure && !receiving && tracking.run.status !== 'error')
      || pendingFailureIsNewer || sameRunConflictUnordered),
  )
  const trackingFailureDismissed = Boolean(
    tracking && trackingFailureKey
    && isFailureDismissed(dismissedFailure, trackingFailureKey, tracking.id, tracking.run.updatedAt),
  )
  const showTrackingFallback = Boolean(
    tracking && !receiving && !hasNewCandidate && !trackingMatchesPendingFailure
    && !trackingSupersededByPendingFailure && !trackingFailureDismissed
    && !terminalTrackingStatus.has(tracking.run.status),
  )

  const scrollToBottom = (smooth = false) => {
    const el = scroll.current
    if (!el) return
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? 'smooth' : 'auto' })
    nearBottom.current = true
    setHasUnread(false)
  }

  useEffect(() => {
    if (!open) return
    requestAnimationFrame(() => scrollToBottom(false))
  }, [open])

  useEffect(() => {
    if (!open || !focusFailureTick) return
    setDismissedFailure(null)
    writeDismissedFailure(jobId, null)
    void runSessionRefresh()
    onConsumeFocusFailure?.()
    requestAnimationFrame(() => scrollToBottom(true))
  }, [open, jobId, focusFailureTick, onConsumeFocusFailure, runSessionRefresh])

  useEffect(() => {
    if (!open) return
    if (asking) {
      scrollToBottom(true)
      return
    }
    const newReply = last?.id !== undefined && prevLastId.current !== undefined && last.id !== prevLastId.current
    prevLastId.current = last?.id
    if (nearBottom.current) {
      scrollToBottom(false)
    } else if (newReply) {
      setHasUnread(true)
    }
  }, [asking, open, last?.id, tracking?.run.status, liveStatus, showPendingFailure])

  useEffect(() => {
    if (!open) return
    const onRevisionStateChanged = (event: Event) => {
      const detailJobId = (event as CustomEvent<string | undefined>).detail
      if (detailJobId && detailJobId !== jobId) return
      void runSessionRefresh()
      const activeTracking = trackingRef.current
      if (activeTracking) void syncTracking(activeTracking.id)
    }
    window.addEventListener(REVISION_STATE_CHANGED, onRevisionStateChanged)
    return () => window.removeEventListener(REVISION_STATE_CHANGED, onRevisionStateChanged)
  }, [open, jobId, syncTracking, runSessionRefresh])

  useEffect(() => {
    if (!open || !tracking || terminalTrackingStatus.has(tracking.run.status)) return
    let cancelled = false
    let timer: number | undefined
    const trackingId = tracking.id
    const delay = receiving ? 2300 : 5000
    const scheduleNext = () => {
      timer = window.setTimeout(async () => {
        await syncTracking(trackingId)
        if (!cancelled) scheduleNext()
      }, delay)
    }
    scheduleNext()
    return () => {
      cancelled = true
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [open, tracking?.id, tracking?.run.status, receiving, syncTracking])

  const chooseModel = async (model: EditorModelSelection) => {
    if (session?.model?.provider === model.provider && session.model.model === model.model
      && session.model.siwcProfileId === model.siwcProfileId) return true
    setSwitchingModel(true)
    setError(null)
    setModelError(undefined)
    try {
      const value = await api.saveEditorModel(jobId, model)
      sessionWriteEpochRef.current += 1
      setSession((old) => old && { ...old, ...value })
      return true
    } catch (err) {
      setError(messageOf(err, '切换总编模型失败。'))
      setModelError(err instanceof ApiError ? err.code : undefined)
      return false
    } finally {
      setSwitchingModel(false)
    }
  }

  const loadOlder = async () => {
    const first = session?.turns[0]
    if (!first) return
    setPending(true)
    setError(null)
    try {
      const older = await api.editorSession(jobId, first.id)
      const height = scroll.current?.scrollHeight ?? 0
      const offset = scroll.current?.scrollTop ?? 0
      setSession((value) => value && { ...value, hasOlder: older.hasOlder, turns: [
        ...older.turns.filter((turn) => !value.turns.some((item) => item.id === turn.id)), ...value.turns,
      ] })
      requestAnimationFrame(() => { if (scroll.current) scroll.current.scrollTop = offset + scroll.current.scrollHeight - height })
    } catch (err) {
      setError(messageOf(err, '无法读取较早的对话。'))
    } finally {
      setPending(false)
    }
  }

  const ask = async (text: string) => {
    const question = text.trim()
    if (!question || asking || pending || switchingModel || !canSend || session?.replying) return
    const requestId = retry.current?.question === question ? retry.current.id : crypto.randomUUID()
    retry.current = { question, id: requestId }
    setAsking(question)
    setLiveStatus('总编正在查证这本书的资料…')
    setError(null)
    setModelError(undefined)
    setInput('')
    try {
      const { turn } = await api.askEditor(jobId, question, requestId)
      sessionWriteEpochRef.current += 1
      setSession((old) => old && {
        ...old, replying: false, statusMessage: null, turns: [...old.turns.filter((item) => item.id !== turn.id), turn],
      })
      retry.current = null
    } catch (err) {
      setInput(question)
      setError(messageOf(err, '总编暂时没有回复，请再试一次。'))
      setModelError(err instanceof ApiError ? err.code : undefined)
    } finally {
      setAsking('')
      setLiveStatus(null)
    }
  }

  const confirm = async (id: number, plan: EditorPlan, from: number | null) => {
    if (pending || receiving || plan.dispatched || plan.expiresAt * 1000 <= Date.now()) return
    setPending(true)
    setError(null)
    try {
      const { revision } = await api.dispatchEditorPlan(jobId, plan.token)
      sessionWriteEpochRef.current += 1
      updateTracking({ id: revision.id, from: plan.mode === 'targeted' ? null : from, run: revision })
      setSession((old) => old && { ...old, turns: old.turns.map((turn) => turn.id === id
        ? { ...turn, answer: { ...turn.answer, plan: { ...plan, dispatched: true } } } : turn) })
      window.dispatchEvent(new CustomEvent(REVISION_DISPATCHED, { detail: jobId }))
    } catch (err) {
      setError(messageOf(err, '返修单提交失败。'))
    } finally {
      setPending(false)
    }
  }

  const confirmRecovery = async (id: number, plan: EditorRecoveryPlan, from: number | null) => {
    if (pending || receiving || plan.dispatched || plan.expiresAt * 1000 <= Date.now()) return
    setPending(true)
    setError(null)
    try {
      const { revision } = await api.dispatchEditorRecovery(jobId, plan.token)
      sessionWriteEpochRef.current += 1
      updateTracking({ id: revision.id, from, run: revision })
      setSession((old) => old && {
        ...old, pendingFailure: null,
        turns: old.turns.map((turn) => turn.id === id
          ? { ...turn, answer: { ...turn.answer, recoveryPlan: { ...plan, dispatched: true } } } : turn),
      })
      window.dispatchEvent(new CustomEvent(REVISION_DISPATCHED, { detail: jobId }))
    } catch (err) {
      setError(messageOf(err, '恢复断点失败。'))
    } finally {
      setPending(false)
    }
  }

  const dismissFailureRecord = (record: DismissedFailure | null, clearTracking: boolean) => {
    if (record) {
      setDismissedFailure(record)
      writeDismissedFailure(jobId, record)
    }
    if (clearTracking) updateTracking(null)
  }

  const dismissPendingFailure = () => {
    if (!pendingFailure || !pendingFailureKey) return
    dismissFailureRecord(
      { key: pendingFailureKey, revisionId: pendingFailure.revisionId, occurredAtMs: parseIsoMs(pendingFailure.occurredAt) },
      trackingMatchesPendingFailure || pendingFailureIsNewer,
    )
  }

  const dismissTrackingFailure = (run: RevisionRun) => {
    dismissFailureRecord(
      { key: failureKeyOfRun(run), revisionId: run.id, occurredAtMs: parseIsoMs(run.updatedAt) },
      true,
    )
  }

  const diagnose = async () => {
    setPending(true)
    setError(null)
    setDismissedFailure(null)
    writeDismissedFailure(jobId, null)
    const activeTracking = trackingRef.current
    const promoteTrackingFailure = Boolean(trackingErrorIsNewer && activeTracking && activeTracking.run.status === 'error')
    const capturedRun = promoteTrackingFailure && activeTracking ? activeTracking.run : null
    const capturedTargetKey = capturedRun ? failureKeyOfRun(capturedRun) : pendingFailureKey
    const capturedTargetRevId = capturedRun?.id ?? pendingFailure?.revisionId ?? null
    const capturedTargetMs = parseIsoMs(capturedRun?.updatedAt ?? pendingFailure?.occurredAt)
    try {
      await api.diagnoseRevision(jobId)
      sessionWriteEpochRef.current += 1
      const promotedFailure: EditorPendingFailure | undefined = capturedRun ? {
        revisionId: capturedRun.id,
        eventId: capturedRun.failureEvent || undefined,
        stage: capturedRun.stage,
        stageLabel: pendingFailure?.stage === capturedRun.stage ? pendingFailure.stageLabel : '修订流程',
        message: capturedRun.error || '修订发生中断。',
        done: capturedRun.done,
        total: capturedRun.total,
        occurredAt: capturedRun.updatedAt,
      } : undefined

      const currentTracking = trackingRef.current
      if (currentTracking && capturedTargetRevId && currentTracking.id === capturedTargetRevId && currentTracking.run.status === 'error') {
        const currentKey = failureKeyOfRun(currentTracking.run)
        const currentMs = parseIsoMs(currentTracking.run.updatedAt)
        const isSameOrOlder = currentKey === capturedTargetKey
          || (capturedTargetMs !== null && currentMs !== null && currentMs < capturedTargetMs)
        if (isSameOrOlder) updateTracking(null)
      }

      setSession((old) => {
        if (!old) return old
        let nextFailure = old.pendingFailure
        if (promotedFailure && old.pendingFailure && old.pendingFailure.revisionId === promotedFailure.revisionId) {
          const oldKey = failureKeyOf(old.pendingFailure)
          const oldMs = parseIsoMs(old.pendingFailure.occurredAt)
          const promotedKey = failureKeyOf(promotedFailure)
          const promotedMs = parseIsoMs(promotedFailure.occurredAt)
          if (oldKey !== promotedKey && oldMs !== null && promotedMs !== null && oldMs < promotedMs) {
            nextFailure = promotedFailure
            if (promotedKey) {
              diagnosedFloorRef.current = { revisionId: promotedFailure.revisionId, occurredAtMs: promotedMs, key: promotedKey }
            }
          }
        }
        return {
          ...old,
          replying: true,
          statusMessage: '总编正在排查中断原因…',
          pendingFailure: nextFailure,
        }
      })
      void runSessionRefresh()
    } catch (err) {
      setError(messageOf(err, '无法排查修订断点。'))
    } finally {
      setPending(false)
    }
  }

  return (
    <>
            <div className="shrink-0 border-b border-line px-4 pb-3 pt-4 sm:px-5">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <h2 className="flex items-center gap-2 text-title font-medium text-ink"><Sparkles className="size-4 text-primary" />总编</h2>
                  <p className="mt-1 truncate text-caption text-muted" title={title}>{title}</p>
                </div>
                <IconButton label="收起总编" size="sm" className="shrink-0" onClick={onClose}><X className="size-4" /></IconButton>
              </div>
            </div>

            <div
              ref={scroll}
              data-editor-scroll
              onScroll={() => {
                const el = scroll.current
                if (!el) return
                const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 72
                nearBottom.current = atBottom
                if (atBottom) setHasUnread(false)
              }}
              className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 py-4 [overflow-anchor:none] sm:px-5"
            >
              <div className="grid gap-4">
                {!session && !error && <Thinking label="正在载入这本书的对话…" />}
                {session && <>
                  {session.turns.length === 0 && !asking && <div className="grid gap-3">
                    <p className="text-body text-muted">可以让我点评评估报告、验收这轮改稿、排查中断报错，或直接提全书修改要求。</p>
                    <div className="flex flex-wrap gap-2">{starters.map(({ icon: Icon, label, prompt }, index) =>
                      <Button key={label} variant="tonal" size="sm" disabled={!canSend || pending || switchingModel || session.replying}
                        onClick={() => { if (index === 2) { setInput(prompt); composer.current?.focus() } else void ask(prompt) }}
                        icon={<Icon className="size-4" />}>{label}</Button>)}</div>
                  </div>}
                  {session.hasOlder && <Button variant="ghost" size="sm" disabled={pending} className="justify-self-center" onClick={() => void loadOlder()}>载入更早的对话</Button>}
                  {session.turns.map(({ id, question, answer }) => (
                    <motion.div
                      key={id}
                      initial={{ opacity: 0, y: 6 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ duration: 0.2, ease: EASE_OUT }}
                      className="grid gap-2.5"
                    >
                      <article className={answer.source === 'revision-failure' ? 'rounded-lg border border-line bg-surface-2 px-3.5 py-3' : 'ml-6 rounded-lg bg-primary/10 px-3.5 py-3'}>
                        <p className="mb-1 text-caption font-medium text-muted">{answer.source === 'revision-failure' ? '断点排查' : '你'}</p>
                        <p className="whitespace-pre-wrap break-words text-body text-ink">{question}</p>
                      </article>
                      <article className="mr-2 rounded-lg bg-surface-2 px-3.5 py-3">
                        <p className="mb-1 text-caption font-medium text-muted">总编</p>
                        <ReplyWithEvidence turnId={id} reply={answer.reply} entries={answer.evidence} />
                        {answer.recoveryStatus && <p className="mt-2 text-caption text-body">{answer.recoveryStatus}</p>}
                        {answer.recoveryPlan && <RecoveryProposal plan={answer.recoveryPlan} pending={pending}
                          enabled={id === lastFailureTurn?.id && diagnosedCurrentFailure && Boolean(pendingFailure) && (!answer.recoveryPlan.stage || answer.recoveryPlan.stage === pendingFailure?.stage) && !asking && !receiving && !answer.recoveryPlan.dispatched && answer.recoveryPlan.expiresAt * 1000 > Date.now()}
                          expired={!answer.recoveryPlan.dispatched && answer.recoveryPlan.expiresAt * 1000 <= Date.now()}
                          onConfirm={(plan) => void confirmRecovery(id, plan, answer.candidateTurn)} />}
                        {answer.recoveryPlan?.dispatched && <p className="mt-2 text-caption text-muted">已确认提交断点恢复</p>}
                        {id === lastFailureTurn?.id && diagnosedCurrentFailure && Boolean(pendingFailure) && !answer.recoveryPlan?.dispatched && !answer.recoveryStatus && <Button variant="tonal" size="sm" className="mt-2"
                          disabled={!canSend || pending || switchingModel || Boolean(asking) || session.replying}
                          onClick={() => void diagnose()}>重新排查断点</Button>}
                        {answer.plan && <Proposal plan={answer.plan} pending={pending}
                          enabled={id === lastAuthorTurn?.id && !asking && !receiving && !answer.plan.dispatched && answer.plan.expiresAt * 1000 > Date.now()}
                          expired={!answer.plan.dispatched && answer.plan.expiresAt * 1000 <= Date.now()}
                          onConfirm={(plan) => void confirm(id, plan, answer.candidateTurn)} />}
                        {answer.plan?.dispatched && <p className="mt-2 text-caption text-muted">修改单已提交</p>}
                      </article>
                    </motion.div>
                  ))}
                  <AnimatePresence>
                    {asking && (
                      <motion.p
                        key="asking-bubble"
                        initial={{ opacity: 0, y: 8, scale: 0.98 }}
                        animate={{ opacity: 1, y: 0, scale: 1 }}
                        exit={{ opacity: 0 }}
                        transition={{ duration: 0.18, ease: EASE_OUT }}
                        className="ml-6 whitespace-pre-wrap break-words rounded-lg bg-primary/10 px-3.5 py-3 text-body text-ink"
                      >
                        {asking}
                      </motion.p>
                    )}
                  </AnimatePresence>
                  {(asking || session.replying) && <Thinking label={liveStatus || session.statusMessage || '总编正在查证这本书的资料…'} />}
                  {showPendingFailure && pendingFailure && (
                    <Alert tone="warning">
                      <div className="grid justify-items-start gap-2">
                        <div>
                          <p className="font-medium">修订在「{pendingFailure.stageLabel}」中断</p>
                          <p className="mt-0.5 break-words text-caption">{pendingFailure.message}</p>
                        </div>
                        {!canSend && (
                          <span className="text-caption text-muted">请在下方先选择总编模型，再点此排查中断原因。</span>
                        )}
                        <div className="flex flex-wrap items-center gap-2">
                          {canSend && (
                            <Button variant="tonal" size="sm" icon={<Wrench className="size-4" />}
                              disabled={pending || switchingModel || Boolean(asking) || session.replying || sameRunConflictUnordered}
                              onClick={() => void diagnose()}>
                              {sameRunConflictUnordered ? '正在同步中断状态…' : diagnosedCurrentFailure ? '重新排查中断' : '让总编排查中断'}
                            </Button>
                          )}
                          <Button variant="ghost" size="sm" disabled={pending || sameRunConflictUnordered} onClick={dismissPendingFailure}>忽略</Button>
                        </div>
                      </div>
                    </Alert>
                  )}
                  {tracking && receiving && <Thinking label="修改已开始，正在生成新版候选稿…" />}
                  {tracking && hasNewCandidate && !trackingSupersededByPendingFailure && (
                    <Alert tone={tracking.run.status === 'ready' ? 'success' : 'warning'} onClose={() => updateTracking(null)}>
                      <div className="grid justify-items-start gap-2">
                        <span>{tracking.run.status === 'ready' ? '新版候选稿已生成。' : '新版候选稿已生成，仍有内容待核实。'}</span>
                        <Button variant="tonal" size="sm" disabled={!canSend || Boolean(asking) || session.replying}
                          onClick={() => void ask('对照改前改后，告诉我这次定向修改改得怎么样，有没有遗漏或改坏的地方？')}>验收这次修改</Button>
                      </div>
                    </Alert>
                  )}
                  {tracking && showTrackingFallback && (
                    tracking.run.status === 'error' ? (
                      <Alert tone="warning">
                        <div className="grid justify-items-start gap-2">
                          <p className="break-words">{tracking.run.error || '修订暂未交付，请查看评估后修订的状态。'}</p>
                          <div className="flex flex-wrap items-center gap-2">
                            {canSend && (
                              tracking.run.workflowVersion === 2 && !tracking.run.isMock ? (
                                <Button variant="tonal" size="sm" icon={<Wrench className="size-4" />}
                                  disabled={pending || switchingModel || Boolean(asking) || session.replying}
                                  onClick={() => void diagnose()}>让总编排查中断</Button>
                              ) : (
                                <Button variant="tonal" size="sm" icon={<Wrench className="size-4" />}
                                  disabled={pending || switchingModel || Boolean(asking) || session.replying}
                                  onClick={() => {
                                    const message = tracking.run.error || '修订运行中断'
                                    dismissTrackingFailure(tracking.run)
                                    void ask(`刚才这轮修订中断了，帮我分析一下原因并建议怎么处理：\n${message}`)
                                  }}>让总编分析</Button>
                              )
                            )}
                            <Button variant="ghost" size="sm" onClick={() => dismissTrackingFailure(tracking.run)}>忽略</Button>
                          </div>
                        </div>
                      </Alert>
                    ) : (
                      <Alert tone="warning" onClose={() => updateTracking(null)}>
                        {tracking.run.status === 'paused'
                          ? '修订已暂停，已保存的批次会保留，可在左侧从断点继续。'
                          : tracking.run.status === 'waiting_author'
                            ? '修订需要你确认关键口径，请在左侧完成确认后继续。'
                            : tracking.run.status === 'waiting_source'
                              ? '修订需要补充可靠原文，请在左侧补齐后继续。'
                              : tracking.run.error || '修订暂未交付，请查看评估后修订的状态。'}
                      </Alert>
                    )
                  )}
                </>}
                <AnimatePresence>
                  {error && <Alert key="editor-error" tone="danger" onClose={() => { setError(null); setModelError(undefined) }}>
                    <span>{error}</span>
                    {signInRequired && <button type="button" className="ml-2 text-primary underline"
                      onClick={manageSiwc}>前往模型管理</button>}
                    {usageLimited && <a className="ml-2 text-primary underline" href="https://chatgpt.com/settings/usage"
                      target="_blank" rel="noreferrer">查看 ChatGPT 用量</a>}
                  </Alert>}
                </AnimatePresence>
              </div>
            </div>

            <div className="relative shrink-0 px-4 pb-4 pt-2 sm:px-5">
              <AnimatePresence>
                {hasUnread && (
                  <motion.div
                    initial={{ opacity: 0, y: 8, scale: 0.94 }}
                    animate={{ opacity: 1, y: 0, scale: 1, transition: { duration: 0.18, ease: EASE_OUT } }}
                    exit={{ opacity: 0, y: 6, scale: 0.96, transition: { duration: 0.12, ease: EASE_EXIT } }}
                    className="pointer-events-none absolute -top-9 inset-x-0 flex justify-center"
                  >
                    <button
                      type="button"
                      onClick={() => scrollToBottom(true)}
                      className="pointer-events-auto inline-flex items-center gap-1 rounded-full border border-line bg-surface px-3 py-1 text-caption font-medium text-primary shadow-raised transition-[background-color,transform] duration-[140ms] hover:bg-primary-soft active:scale-95"
                    >
                      <ArrowDown className="size-3.5" />查看新回复
                    </button>
                  </motion.div>
                )}
              </AnimatePresence>
              <form className="grid gap-1 rounded-2xl border border-line bg-canvas px-2.5 pb-2 pt-2.5 transition-[border-color,box-shadow] duration-[160ms] ease-[var(--ease-standard)] focus-within:border-primary/50 focus-within:ring-4 focus-within:ring-primary/10"
                onSubmit={(event) => { event.preventDefault(); void ask(input) }}>
                <textarea
                  ref={composer}
                  value={input}
                  onChange={(event) => setInput(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
                      event.preventDefault()
                      void ask(input)
                    }
                  }}
                  className="max-h-32 min-h-14 resize-y bg-transparent px-1.5 text-body leading-relaxed text-ink outline-none"
                  maxLength={2400} rows={2} aria-label="问总编"
                  placeholder={canSend ? '例如：帮我把全书真实国家名虚构化，或点评这份评估报告（Enter 发送）' : '在下方选择模型后开始对话'}
                />
                <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-2">
                  <div className="flex min-w-0 items-center gap-2">
                    <EditorModelMenu catalog={catalog} selected={session?.model ?? null} choose={chooseModel}
                      disabled={loading || !session || switchingModel || Boolean(asking) || Boolean(session?.replying)} />
                    <span className="hidden truncate text-[11px] text-muted sm:inline">Shift+Enter 换行</span>
                  </div>
                  <Button type="submit" variant="primary" size="sm" icon={<Send className="size-4" />}
                    disabled={!canSend || pending || switchingModel || Boolean(asking) || Boolean(session?.replying) || !input.trim()} loading={Boolean(asking)}>发送</Button>
                </div>
              </form>
              {usingSiwc && <p className="mt-2 px-1 text-caption text-muted">
                {canSend ? '使用 ChatGPT 计划' : siwc?.configured && siwc.profileId !== session?.model?.siwcProfileId
                  ? 'ChatGPT 账号已变更，请重新选择模型。' : '请在模型管理检查 ChatGPT 授权和模型目录。'}
                {' · '}
                {canSend ? <a className="text-primary underline" href="https://chatgpt.com/settings/usage"
                  target="_blank" rel="noreferrer">管理用量</a>
                  : <button type="button" className="text-primary underline" onClick={manageSiwc}>模型管理</button>}
              </p>}
            </div>
    </>
  )
}
