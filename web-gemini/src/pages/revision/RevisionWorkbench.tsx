import { useEffect, useMemo, useRef, useState } from 'react'
import { AnimatePresence, motion, useReducedMotion } from 'motion/react'
import {
  Activity, AlertTriangle, BookOpenCheck, Check, CheckCircle2, Clock, FileCheck2,
  GitBranch, Layers, ListChecks, PenLine, RefreshCw, Search, ShieldCheck, Sparkles, Wrench,
} from 'lucide-react'
import { api } from '../../lib/api'
import { cn } from '../../lib/cn'
import { formatDateTime, formatNumber, messageOf, PRIORITY_META } from '../../lib/format'
import type { Tone } from '../../lib/format'
import { EASE_OUT, SPRING_TACTILE } from '../../lib/motion'
import type {
  RevisionActiveUnit,
  RevisionChapterDetail,
  RevisionChapterVisualState,
  RevisionGraphNodeId,
  RevisionLoopKind,
  RevisionPassInfo,
  RevisionRun,
  RevisionStageBar,
  RevisionTimelineEvent,
  RevisionVisualChapter,
  RevisionVisualEdge,
  RevisionVisualNode,
  RevisionVisualSnapshot,
} from '../../lib/types'
import { Alert, Badge, Disclosure, Drawer, Progress, Tag, Thinking } from '../../components/ui'

/* ---------------- Layout geometry for Revision LangGraph topology ---------------- */

const GRAPH_W = 856
const GRAPH_H = 278

const GRAPH_NODES: ReadonlyArray<{
  id: RevisionGraphNodeId
  label: string
  icon: typeof Search
  x: number
  y: number
  branch?: boolean
}> = [
  { id: 'prepare', label: '准备映射', icon: Layers, x: 104, y: 50 },
  { id: 'audit', label: '原稿审计', icon: Search, x: 310, y: 50 },
  { id: 'ledger', label: '锁定台账', icon: BookOpenCheck, x: 516, y: 50 },
  { id: 'edit', label: '分卷改写', icon: PenLine, x: 722, y: 50 },
  { id: 'repair', label: '自动返修', icon: Wrench, x: 702, y: 138, branch: true },
  { id: 'hard', label: '脚本硬检', icon: ShieldCheck, x: 722, y: 226 },
  { id: 'review', label: '独立终审', icon: ListChecks, x: 516, y: 226 },
  { id: 'finish', label: '合稿交付', icon: FileCheck2, x: 310, y: 226 },
]

interface GraphEdgeDef {
  from: RevisionGraphNodeId | 'start'
  to: RevisionGraphNodeId
  d: string
  kind: 'forward' | 'loop'
  dynamic?: boolean
  label?: { text: string; x: number; y: number; anchor?: 'start' | 'middle' | 'end' }
}

const GRAPH_EDGES: ReadonlyArray<GraphEdgeDef> = [
  { from: 'prepare', to: 'audit', d: 'M 180 50 H 232', kind: 'forward' },
  { from: 'audit', to: 'ledger', d: 'M 386 50 H 438', kind: 'forward' },
  { from: 'ledger', to: 'edit', d: 'M 592 50 H 644', kind: 'forward' },
  { from: 'edit', to: 'hard', d: 'M 798 50 H 824 Q 834 50 834 60 V 216 Q 834 226 824 226 H 800', kind: 'forward' },
  { from: 'hard', to: 'review', d: 'M 646 226 H 594', kind: 'forward' },
  { from: 'review', to: 'finish', d: 'M 440 226 H 388', kind: 'forward' },
  {
    from: 'review',
    to: 'ledger',
    d: 'M 516 204 V 74',
    kind: 'loop',
    label: { text: '跨章联动', x: 526, y: 142, anchor: 'start' },
  },
  { from: 'hard', to: 'repair', d: 'M 702 204 V 162', kind: 'loop' },
  {
    from: 'review',
    to: 'repair',
    d: 'M 578 204 C 594 176 604 138 624 138',
    kind: 'loop',
    label: { text: '返修回流', x: 610, y: 184, anchor: 'middle' },
  },
  { from: 'repair', to: 'edit', d: 'M 702 116 V 74', kind: 'loop' },
  { from: 'start', to: 'edit', d: 'M 640 12 Q 686 12 706 28', kind: 'forward', dynamic: true, label: { text: '定向直入', x: 642, y: 10, anchor: 'end' } },
  { from: 'prepare', to: 'edit', d: 'M 156 28 Q 413 4 670 28', kind: 'forward', dynamic: true, label: { text: '定向直达', x: 413, y: 14, anchor: 'middle' } },
  { from: 'hard', to: 'finish', d: 'M 722 248 V 258 Q 722 266 714 266 H 318 Q 310 266 310 258 V 250', kind: 'forward', dynamic: true },
  { from: 'repair', to: 'finish', d: 'M 626 146 Q 460 166 330 202', kind: 'loop', dynamic: true },
]

const NODE_LABELS: Record<RevisionGraphNodeId, string> = {
  prepare: '准备映射',
  audit: '原稿审计',
  ledger: '锁定台账',
  edit: '分卷改写',
  hard: '脚本硬检',
  review: '独立终审',
  repair: '自动返修',
  finish: '合稿交付',
}

const LOOP_BADGE: Record<RevisionLoopKind, { label: string; tone: Tone } | null> = {
  none: null,
  semantic_delta: { label: '跨章联动升级台账', tone: 'warning' },
  auto_repair: { label: '自动返修回环', tone: 'warning' },
  manual_repair: { label: '人工定向返修', tone: 'primary' },
  evaluation_round: { label: '新一轮评估精修', tone: 'primary' },
  restore: { label: '原文补齐续跑', tone: 'primary' },
  author_decision: { label: '口径确认后续跑', tone: 'primary' },
}

const ACTIVE_UNIT_LABEL: Record<RevisionActiveUnit['kind'], string> = {
  audit: '审计',
  ledger: '台账',
  edit: '改写',
  review: '终审',
  join: '卷间接缝',
  hard: '硬检',
}

const CHAPTER_STATE_META: Record<RevisionChapterVisualState, { label: string; tone: Tone }> = {
  pending: { label: '待处理', tone: 'neutral' },
  audited: { label: '已审计', tone: 'neutral' },
  edited: { label: '已处理（未改字）', tone: 'neutral' },
  changed: { label: '已改写', tone: 'primary' },
  reviewed: { label: '已验收', tone: 'success' },
  needs_review: { label: '待核实/有问题', tone: 'warning' },
  source_defect: { label: '原文缺损/阻塞', tone: 'danger' },
}

const DECISION_LABEL: Record<string, { label: string; tone: Tone }> = {
  adopt: { label: '采纳修改', tone: 'primary' },
  adapt: { label: '方案改编', tone: 'primary' },
  skip: { label: '保留原文', tone: 'neutral' },
  needs_review: { label: '待复核', tone: 'warning' },
}

const DIFF_BASIS_LABEL: Record<RevisionChapterDetail['diffBasis'], string> = {
  snapshot: '对照原稿快照',
  effective_source: '对照补齐后的原文',
  previous_candidate: '对照上一版候选稿',
}

function formatChapterSpan(chapters: number[]): string {
  if (!chapters.length) return ''
  const sorted = [...new Set(chapters)].sort((a, b) => a - b)
  if (sorted.length === 1) return `第 ${sorted[0]} 章`
  const contiguous = sorted[sorted.length - 1] - sorted[0] + 1 === sorted.length
  if (contiguous) return `第 ${sorted[0]}–${sorted[sorted.length - 1]} 章`
  if (sorted.length <= 4) return `第 ${sorted.join('、')} 章`
  return `第 ${sorted.slice(0, 3).join('、')} 等 ${sorted.length} 章`
}

function formatDelta(delta: number): string {
  if (delta === 0) return '字数持平'
  return `${delta > 0 ? '+' : ''}${formatNumber(delta)} 字`
}

function describeTimelineEvent(ev: RevisionTimelineEvent): { title: string; detail?: string; tone: Tone } {
  const nodeName = NODE_LABELS[ev.node] ?? ev.node
  const roundHint = ev.turn > 0 ? `第 ${ev.turn + 1} 轮 · ` : ''
  switch (ev.type) {
    case 'turn_started':
      return { title: `${roundHint}启动修订任务`, detail: `进入 ${nodeName}`, tone: 'primary' }
    case 'resumed':
      return { title: '从断点恢复运行', detail: `继续 ${nodeName}`, tone: 'primary' }
    case 'stage_started':
      return { title: `进入「${nodeName}」`, detail: ev.ledgerVersion ? `当前台账 v${ev.ledgerVersion}` : undefined, tone: 'primary' }
    case 'stage_completed':
      return { title: `完成「${nodeName}」`, detail: ev.ledgerVersion ? `台账 v${ev.ledgerVersion}` : undefined, tone: 'success' }
    case 'ledger_upgraded':
      return { title: `锁定台账升级至 v${ev.ledgerVersion}`, detail: '已按最新审校或作者口径更新全书约束', tone: 'primary' }
    case 'semantic_delta':
      return { title: '终审发现跨章联动', detail: `自动触发台账增补（台账 v${ev.ledgerVersion}）并复修受影响章节`, tone: 'warning' }
    case 'auto_repair':
      return { title: `触发自动返修（第 ${Math.max(1, ev.attempt)} 次）`, detail: '硬检或终审发现需修复项，自动回流编辑并复检', tone: 'warning' }
    case 'source_restored':
      return { title: '已补充可靠原文', detail: '恢复受阻塞章节并继续本轮修订', tone: 'primary' }
    case 'waiting_author':
      return { title: '等待作者确认关键口径', tone: 'warning' }
    case 'waiting_source':
      return { title: '存在原文缺损，待补充原文', tone: 'warning' }
    case 'paused':
      return { title: '任务已暂停', detail: '已完成批次已安全落盘，随时可从断点续跑', tone: 'warning' }
    case 'error':
      return { title: `「${nodeName}」阶段运行中断`, detail: '已完成批次已保存，可查看原因或让总编排查', tone: 'danger' }
    case 'candidate_published':
      return { title: `${roundHint}候选稿已交付`, detail: `台账 v${ev.ledgerVersion || 1}`, tone: 'success' }
    case 'applied':
      return { title: '候选稿已写回正式正文', tone: 'success' }
    case 'archived':
      return { title: '本轮修订已归档结束', tone: 'neutral' }
    case 'checkpoint':
    default:
      return { title: `当前处于「${nodeName}」`, detail: ev.ledgerVersion ? `台账 v${ev.ledgerVersion}` : undefined, tone: 'neutral' }
  }
}

/* ---------------- Dual Monotonic Progress Header ---------------- */

export function RevisionDualProgress({
  run,
  visual,
  stageLabelText,
  pendingPause,
}: {
  run: RevisionRun
  visual: RevisionVisualSnapshot | null
  stageLabelText: string
  pendingPause: boolean
}) {
  const running = run.status === 'running'
  const paused = run.status === 'paused' || run.status === 'waiting_author' || run.status === 'waiting_source'
  const failed = run.status === 'error'
  const complete = run.status === 'ready' || run.status === 'needs_review' || run.status === 'applied'

  const visualFresh = Boolean(visual && visual.progressSeq >= (run.progressSeq ?? 0))
  const overall = (visualFresh ? visual?.overallProgress : run.overallProgress)
    ?? visual?.overallProgress
    ?? run.overallProgress
    ?? (complete ? 100 : run.total > 0 ? Math.round((run.done / run.total) * 100) : 0)
  const stageBar: RevisionStageBar = (visualFresh ? visual?.stageBar : run.stageBar)
    ?? visual?.stageBar
    ?? run.stageBar
    ?? {
      stage: run.stage,
      node: run.stage === 'hotfix' || run.stage === 'repair' ? 'edit' : run.stage === 'recheck' || run.stage === 'hotcheck' ? 'review' : run.stage,
      label: stageLabelText,
      done: run.done,
      total: run.total,
      unit: run.total > 1 ? 'batch' : 'step',
      status: running ? 'running' : paused ? 'paused' : failed ? 'error' : complete ? 'completed' : 'pending',
    }
  const passInfo: RevisionPassInfo | undefined = (visualFresh ? visual?.passInfo : run.passInfo)
    ?? visual?.passInfo
    ?? run.passInfo
  const loopMeta = passInfo ? LOOP_BADGE[passInfo.loopKind] : null
  const activeUnits = visual?.activeUnits ?? []

  const overallTone: 'gradient' | Tone = running ? 'gradient' : failed ? 'danger' : paused ? 'warning' : complete ? 'success' : 'primary'
  const stageUnitText = stageBar.unit === 'step' ? '步' : '批'

  return (
    <div className="mt-4 grid gap-3 rounded-lg border border-line bg-surface-2/55 p-4" data-revision-progress="">
      {/* Primary monotonic overall progress */}
      <div className="grid gap-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-body font-medium text-ink">本轮总进度</span>
            {passInfo && passInfo.turn > 0 && (
              <Badge tone="neutral">第 {passInfo.turn + 1} 轮</Badge>
            )}
            {loopMeta && (
              <Badge tone={loopMeta.tone} icon={<RefreshCw className="size-3" />}>
                {loopMeta.label}
                {passInfo?.loopKind === 'semantic_delta' && passInfo.ledgerVersion ? ` · 台账 v${passInfo.ledgerVersion}` : ''}
                {passInfo?.loopKind === 'auto_repair' && passInfo.attempt ? ` · 第 ${passInfo.attempt} 次` : ''}
                {passInfo?.affectedCount ? ` · ${passInfo.affectedCount} 章` : ''}
              </Badge>
            )}
          </div>
          <span className="text-title font-semibold tabular-nums text-ink" data-overall-progress={overall}>
            {overall}%
          </span>
        </div>
        <Progress
          size="md"
          value={overall}
          max={100}
          tone={overallTone}
          animated={running}
          label="全书修订总进度"
        />
        {passInfo?.loopReason && passInfo.loopKind !== 'none' && (
          <p className="text-caption text-muted">{passInfo.loopReason}</p>
        )}
      </div>

      {/* Secondary current-stage batch progress */}
      <div className="grid gap-1.5 border-t border-line/70 pt-3">
        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
          <div className="flex flex-wrap items-center gap-2 text-caption">
            {running ? (
              <Thinking label={run.pauseRequested || pendingPause ? '正在安全停下当前批次…' : `当前步骤 · ${stageBar.label}`} />
            ) : (
              <span className="font-medium text-body">当前步骤 · {stageBar.label}</span>
            )}
            {passInfo && passInfo.stagePass > 1 && (
              <Tag className="h-5 px-1.5 text-[11px] tabular-nums">第 {passInfo.stagePass} 遍</Tag>
            )}
          </div>
          {stageBar.total > 0 && (
            <span className="text-caption tabular-nums text-muted" data-stage-progress={`${stageBar.done}/${stageBar.total}`}>
              本步骤 {stageBar.done}/{stageBar.total} {stageUnitText}
            </span>
          )}
        </div>
        {stageBar.total > 0 && (
          <Progress
            size="sm"
            value={stageBar.done}
            max={stageBar.total}
            tone={failed ? 'danger' : paused ? 'warning' : 'primary'}
            animated={running}
            label="当前修订步骤进度"
          />
        )}
      </div>

      {/* Live in-flight batches */}
      {running && activeUnits.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 pt-0.5" aria-label="正在并发处理的批次">
          <span className="inline-flex items-center gap-1 text-caption text-muted">
            <Activity className="size-3.5 text-primary" aria-hidden />
            实时执行
          </span>
          {activeUnits.map((unit) => (
            <span
              key={`${unit.stage}:${unit.slot}`}
              className="inline-flex items-center gap-1.5 rounded-full border border-primary/25 bg-primary-soft px-2.5 py-0.5 text-[11px] font-medium text-primary"
            >
              <span className="size-1.5 animate-pulse rounded-full bg-g-blue" aria-hidden />
              <span>{ACTIVE_UNIT_LABEL[unit.kind] || unit.kind}</span>
              {unit.chapters.length > 0 && <span className="tabular-nums">{formatChapterSpan(unit.chapters)}</span>}
            </span>
          ))}
        </div>
      )}
    </div>
  )
}

/* ---------------- Interactive Revision Topology Graph ---------------- */

function RevisionTopologyGraph({
  visual,
}: {
  visual: RevisionVisualSnapshot
}) {
  const reducedMotion = useReducedMotion()
  const { graph, status, stageBar } = visual
  const running = status === 'running'
  const paused = status === 'paused' || status === 'waiting_author' || status === 'waiting_source'
  const failed = status === 'error'
  const finished = status === 'ready' || status === 'needs_review' || status === 'applied'

  const nodeById = useMemo(() => {
    const map = new Map<RevisionGraphNodeId, RevisionVisualNode>()
    for (const node of graph.nodes) map.set(node.id, node)
    return map
  }, [graph.nodes])

  const edgeByKey = useMemo(() => {
    const map = new Map<string, RevisionVisualEdge>()
    for (const edge of graph.edges) map.set(`${edge.from}->${edge.to}`, edge)
    return map
  }, [graph.edges])

  const currentNode: RevisionGraphNodeId = graph.activeNode ?? graph.errorNode ?? stageBar.node
  const inferredPrefix = graph.countQuality === 'inferred' ? '≥' : ''

  return (
    <div className="mt-4 overflow-hidden rounded-lg border border-line bg-surface" aria-label="全书修订拓扑流程图">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-2.5">
        <div className="flex items-center gap-2">
          <GitBranch className="size-4 text-primary" aria-hidden />
          <span className="text-body font-medium text-ink">修订流水线与回环视图</span>
        </div>
        <span className="text-caption text-muted">
          实线为主流程，虚线为跨章联动或自动返修支路
        </span>
      </div>

      <div tabIndex={0} className="overflow-x-auto px-4 py-3" aria-label="修订流程图，可横向滚动">
        <div className="relative mx-auto min-w-[680px]" style={{ aspectRatio: `${GRAPH_W} / ${GRAPH_H}` }}>
          <svg viewBox={`0 0 ${GRAPH_W} ${GRAPH_H}`} preserveAspectRatio="none" className="absolute inset-0 size-full overflow-visible" aria-hidden>
            <defs>
              <marker id="rev-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M0 0 L8 4 L0 8 z" fill="context-stroke" />
              </marker>
              <linearGradient id="rev-flow" x1="0" x2="1">
                <stop offset="0%" stopColor="var(--color-g-blue)" />
                <stop offset="50%" stopColor="var(--color-primary)" />
                <stop offset="100%" stopColor="var(--color-g-yellow)" />
              </linearGradient>
            </defs>

            {GRAPH_EDGES.map((edgeDef) => {
              const key = `${edgeDef.from}->${edgeDef.to}`
              const liveEdge = edgeByKey.get(key)
              const visits = liveEdge?.visits ?? 0
              const active = running && (
                graph.activeEdge === key
                || (
                  !graph.activeEdge
                  && graph.activeNode === edgeDef.to
                  && (
                    (edgeDef.kind === 'loop' && edgeDef.from === 'review' && edgeDef.to === 'ledger' && visual.passInfo.loopKind === 'semantic_delta')
                    || (edgeDef.kind === 'loop' && edgeDef.to === 'edit' && visual.stage === 'repair')
                    || (edgeDef.kind === 'forward' && visits > 0 && graph.lastNode === edgeDef.from)
                  )
                )
              )
              const travelled = visits > 0
              if (edgeDef.dynamic && !travelled && !active) return null
              return (
                <g key={key}>
                  <path
                    d={edgeDef.d}
                    fill="none"
                    strokeWidth={active ? 2.4 : travelled ? 1.8 : 1.3}
                    strokeDasharray={edgeDef.kind === 'loop' ? '5 4' : undefined}
                    markerEnd="url(#rev-arrow)"
                    className={cn(
                      'transition-[stroke,stroke-width] duration-300',
                      active
                        ? 'stroke-g-blue'
                        : travelled
                          ? edgeDef.kind === 'loop' ? 'stroke-warning/75' : 'stroke-primary/65'
                          : 'stroke-line-strong/85',
                    )}
                  />
                  {edgeDef.label && (
                    <text
                      x={edgeDef.label.x}
                      y={edgeDef.label.y}
                      textAnchor={edgeDef.label.anchor ?? 'middle'}
                      className={cn(
                        'select-none text-[11px] font-medium transition-colors duration-200',
                        active ? 'fill-primary' : travelled ? 'fill-warning' : 'fill-muted',
                      )}
                    >
                      {edgeDef.label.text}{visits > 0 ? ` ×${inferredPrefix}${visits}` : ''}
                    </text>
                  )}
                  {active && !reducedMotion && (
                    <>
                      <motion.path
                        d={edgeDef.d}
                        fill="none"
                        stroke="url(#rev-flow)"
                        strokeWidth={2.8}
                        strokeLinecap="round"
                        strokeDasharray="6 14"
                        animate={{ strokeDashoffset: [20, 0] }}
                        transition={{ duration: 0.65, repeat: Infinity, ease: 'linear' }}
                      />
                      <circle r="3.2" fill="url(#rev-flow)">
                        <animateMotion dur="1.2s" repeatCount="indefinite" path={edgeDef.d} />
                      </circle>
                    </>
                  )}
                </g>
              )
            })}
          </svg>

          <ol>
            {GRAPH_NODES.map((nodeDef) => {
              const info = nodeById.get(nodeDef.id)
              const visits = info?.visits ?? 0
              const isRunning = running && graph.activeNode === nodeDef.id
              const isError = failed && (graph.errorNode === nodeDef.id || currentNode === nodeDef.id)
              const isPaused = paused && currentNode === nodeDef.id
              const isCompleted = !isRunning && !isError && !isPaused && (visits > 0 || (finished && nodeDef.id === 'finish'))
              const Icon = nodeDef.icon

              let subtitle = nodeDef.branch ? '按需触发' : '待执行'
              if (isRunning) {
                subtitle = stageBar.node === nodeDef.id && stageBar.total > 0
                  ? `执行中 ${stageBar.done}/${stageBar.total}`
                  : '执行中'
              } else if (isError) {
                subtitle = '中断待处理'
              } else if (isPaused) {
                subtitle = status === 'paused' ? '已暂停' : '等待确认'
              } else if (isCompleted) {
                subtitle = visits > 1 ? `已执行 ${inferredPrefix}${visits} 遍` : '已完成'
              }

              return (
                <li
                  key={nodeDef.id}
                  data-rev-node={nodeDef.id}
                  aria-current={isRunning ? 'step' : undefined}
                  className="absolute -translate-x-1/2 -translate-y-1/2"
                  style={{ left: `${(nodeDef.x / GRAPH_W) * 100}%`, top: `${(nodeDef.y / GRAPH_H) * 100}%` }}
                >
                  {isRunning && (
                    <motion.span
                      aria-hidden
                      className="pointer-events-none absolute -inset-1.5 rounded-full bg-[image:var(--nf-gradient-soft)]"
                      animate={reducedMotion ? { opacity: 0.65 } : { opacity: [0.35, 0.85, 0.35], scale: [0.98, 1.03, 0.98] }}
                      transition={reducedMotion ? { duration: 0 } : { duration: 2.2, repeat: Infinity, ease: 'easeInOut' }}
                    />
                  )}
                  <motion.div
                    animate={isRunning ? { scale: 1.03 } : { scale: 1 }}
                    transition={SPRING_TACTILE}
                    className={cn(
                      'relative flex w-[152px] items-center gap-2 rounded-full border bg-surface py-1.5 pl-1.5 pr-2.5 transition-[border-color,background-color] duration-200',
                      isRunning && 'nf-glow-border border-line',
                      !isRunning && isError && 'border-danger/50 bg-danger-soft',
                      !isRunning && isPaused && 'border-warning/50 bg-warning-soft',
                      !isRunning && isCompleted && 'border-primary/35 shadow-card',
                      !isRunning && !isError && !isPaused && !isCompleted && (nodeDef.branch ? 'border-dashed border-line-strong' : 'border-line'),
                    )}
                  >
                    <span
                      className={cn(
                        'grid size-7 shrink-0 place-items-center rounded-full transition-colors duration-200',
                        isRunning
                          ? 'nf-gradient-bg is-animated text-white'
                          : isError
                            ? 'bg-danger text-white'
                            : isPaused
                              ? 'bg-warning-soft text-warning'
                              : isCompleted
                                ? 'bg-primary-soft text-primary'
                                : 'bg-surface-2 text-muted',
                      )}
                    >
                      <Icon className="size-3.5" aria-hidden />
                    </span>
                    <span className="min-w-0 leading-tight">
                      <span className={cn('block truncate text-caption font-medium', isRunning || isCompleted ? 'text-ink' : 'text-body')}>
                        {nodeDef.label}
                      </span>
                      <span className={cn('block truncate text-[11px] tabular-nums', isRunning ? 'font-medium text-primary' : isError ? 'text-danger' : isPaused ? 'text-warning' : 'text-muted')}>
                        {subtitle}
                      </span>
                    </span>
                    {isCompleted && (
                      <Check className="ml-auto size-3.5 shrink-0 text-primary" aria-hidden />
                    )}
                  </motion.div>
                </li>
              )
            })}
          </ol>
        </div>
      </div>
    </div>
  )
}

/* ---------------- Full-Book Volume & Chapter Visual Matrix ---------------- */

type ChapterFilter = 'all' | 'active' | 'changed' | 'issues' | 'targeted'

function chapterTileStyle(ch: RevisionVisualChapter, active: boolean): string {
  if (active) {
    return 'nf-glow-border border-primary/50 bg-primary-soft text-primary font-semibold'
  }
  if (ch.state === 'source_defect') {
    return 'border-danger/50 bg-danger-soft text-danger font-medium'
  }
  if (ch.state === 'needs_review') {
    return 'border-warning/50 bg-warning-soft text-warning font-medium'
  }
  if (ch.state === 'reviewed' && ch.changed) {
    return 'border-success/45 bg-success-soft text-success font-medium'
  }
  if (ch.changed || ch.state === 'changed') {
    return 'border-primary/40 bg-primary-soft/80 text-primary font-medium'
  }
  if (ch.state === 'reviewed') {
    return 'border-success/30 bg-surface text-ink'
  }
  if (ch.state === 'audited' || ch.state === 'edited') {
    return 'border-line-strong/80 bg-surface-2 text-body'
  }
  return 'border-line bg-surface text-muted'
}

function RevisionChapterMatrix({
  run,
  visual,
  selectedChapter,
  onSelectChapter,
}: {
  run: RevisionRun
  visual: RevisionVisualSnapshot
  selectedChapter: number | null
  onSelectChapter: (chapter: number) => void
}) {
  const [filter, setFilter] = useState<ChapterFilter>('all')
  const { summary, volumes, chapters, activeUnits, passInfo } = visual

  const activeChapterSet = useMemo(() => {
    const set = new Set<number>()
    if (visual.status === 'running') {
      for (const unit of activeUnits) {
        for (const n of unit.chapters) set.add(n)
      }
    }
    return set
  }, [activeUnits, visual.status])

  const totalCharDelta = useMemo(
    () => chapters.reduce((acc, ch) => acc + (ch.afterChars - ch.beforeChars), 0),
    [chapters],
  )

  const counts = useMemo(() => ({
    all: chapters.length,
    active: chapters.filter((c) => activeChapterSet.has(c.chapter)).length,
    changed: chapters.filter((c) => c.changed).length,
    issues: chapters.filter((c) => c.state === 'source_defect' || c.state === 'needs_review' || c.findingCount > 0).length,
    targeted: chapters.filter((c) => c.targeted).length,
  }), [chapters, activeChapterSet])

  const chaptersByVolume = useMemo(() => {
    const map = new Map<number, RevisionVisualChapter[]>()
    for (const ch of chapters) {
      const volNum = ch.volume ?? 1
      const list = map.get(volNum) ?? []
      list.push(ch)
      map.set(volNum, list)
    }
    return map
  }, [chapters])

  const matchesFilter = (ch: RevisionVisualChapter) => {
    if (filter === 'all') return true
    if (filter === 'active') return activeChapterSet.has(ch.chapter)
    if (filter === 'changed') return ch.changed
    if (filter === 'targeted') return ch.targeted
    return ch.state === 'source_defect' || ch.state === 'needs_review' || ch.findingCount > 0
  }

  const filterButtons: Array<{ key: ChapterFilter; label: string; count: number }> = [
    { key: 'all', label: '全部', count: counts.all },
    ...(counts.active > 0 ? [{ key: 'active' as const, label: '处理中', count: counts.active }] : []),
    { key: 'changed', label: '已改动', count: counts.changed },
    { key: 'issues', label: '待核实/问题', count: counts.issues },
    ...(counts.targeted > 0 && counts.targeted < counts.all ? [{ key: 'targeted' as const, label: '本轮涉及', count: counts.targeted }] : []),
  ]

  const p0 = run.remainingIssueCounts?.P0 ?? run.blockingCount ?? 0
  const p1 = run.remainingIssueCounts?.P1 ?? 0
  const p2 = run.remainingIssueCounts?.P2 ?? 0
  const reviewedCount = summary.stateCounts.reviewed ?? 0

  return (
    <div className="mt-4 grid gap-3" aria-label="全书章节修订地图">
      {/* Compact 4-metric summary strip */}
      <div className="grid grid-cols-2 gap-2.5 lg:grid-cols-4">
        <div className="rounded-lg border border-line bg-surface px-3.5 py-2.5">
          <p className="text-caption text-muted">已改动章节</p>
          <p className="mt-0.5 text-title font-semibold tabular-nums text-ink">
            {summary.changedCount} <span className="text-caption font-normal text-muted">/ {summary.chapterCount} 章</span>
          </p>
          <p className="mt-0.5 text-[11px] tabular-nums text-muted">{formatDelta(totalCharDelta)}</p>
        </div>
        <div className="rounded-lg border border-line bg-surface px-3.5 py-2.5">
          <p className="text-caption text-muted">台账与验收</p>
          <p className="mt-0.5 text-title font-semibold tabular-nums text-ink">
            {passInfo.ledgerVersion ? `台账 v${passInfo.ledgerVersion}` : '台账待生成'}
          </p>
          <p className="mt-0.5 text-[11px] tabular-nums text-muted">
            已通过终审 {reviewedCount} 章{run.reportIssueCount !== undefined ? ` · 报告 ${run.reportIssueCount} 条` : ''}
          </p>
        </div>
        <div className="rounded-lg border border-line bg-surface px-3.5 py-2.5">
          <p className="text-caption text-muted">审校问题</p>
          <p className="mt-0.5 flex flex-wrap items-baseline gap-1.5 text-title font-semibold tabular-nums text-ink">
            <span className={p0 > 0 ? 'text-danger' : 'text-ink'}>P0 {p0}</span>
            {run.remainingIssueCounts ? (
              <span className="text-caption font-normal text-muted">· P1 {p1} · P2 {p2}</span>
            ) : (
              <span className="text-caption font-normal text-muted">· 发现 {summary.findingCount} 项</span>
            )}
          </p>
          <p className="mt-0.5 text-[11px] tabular-nums text-muted">
            {counts.issues > 0 ? `${counts.issues} 章含待核实项` : '暂无未结阻塞'}
          </p>
        </div>
        <div className="rounded-lg border border-line bg-surface px-3.5 py-2.5">
          <p className="text-caption text-muted">联动与返修</p>
          <p className="mt-0.5 text-title font-semibold tabular-nums text-ink">
            联动 {passInfo.autoAmendments}
            <span className="mx-1 text-caption font-normal text-muted">·</span>
            返修 {passInfo.attempt}
          </p>
          <p className="mt-0.5 text-[11px] tabular-nums text-muted">
            {passInfo.reviewScope === 'incremental' && passInfo.affectedCount > 0
              ? `当前涉及 ${passInfo.affectedCount} 章`
              : `全书 ${volumes.length} 卷`}
          </p>
        </div>
      </div>

      {/* Chapter Matrix card */}
      <div className="rounded-lg border border-line bg-surface p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-body font-medium text-ink">全书章节修订矩阵</h3>
            <p className="text-caption text-muted">点击任意章节，查看该章的台账裁决、改动理由、问题和段落对照。</p>
          </div>
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="章节状态筛选">
            {filterButtons.map((btn) => (
              <button
                key={btn.key}
                type="button"
                aria-pressed={filter === btn.key}
                onClick={() => setFilter(btn.key)}
                className={cn(
                  'inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-caption transition-colors duration-150',
                  filter === btn.key
                    ? 'border-primary/40 bg-primary-soft font-medium text-primary'
                    : 'border-line bg-surface text-muted hover:bg-surface-2 hover:text-ink',
                )}
              >
                <span>{btn.label}</span>
                <span className="tabular-nums opacity-80">{btn.count}</span>
              </button>
            ))}
          </div>
        </div>

        {/* Compact color legend */}
        <div className="mt-3 flex flex-wrap items-center gap-x-3.5 gap-y-1 text-[11px] text-muted">
          <span className="inline-flex items-center gap-1.5"><span className="size-2.5 rounded-[3px] border border-primary/50 bg-primary-soft" />处理中 / 已改写</span>
          <span className="inline-flex items-center gap-1.5"><span className="size-2.5 rounded-[3px] border border-success/45 bg-success-soft" />已验收（已改）</span>
          <span className="inline-flex items-center gap-1.5"><span className="size-2.5 rounded-[3px] border border-warning/50 bg-warning-soft" />待核实 / 有问题</span>
          <span className="inline-flex items-center gap-1.5"><span className="size-2.5 rounded-[3px] border border-danger/50 bg-danger-soft" />原文缺损 / 阻塞</span>
          <span className="inline-flex items-center gap-1.5"><span className="size-2.5 rounded-[3px] border border-line-strong bg-surface-2" />已审计 / 未改字</span>
          <span className="inline-flex items-center gap-1.5"><span className="size-1.5 rounded-full bg-g-yellow" />本轮局部涉及</span>
        </div>

        {/* Volumes & chapter tiles */}
        <div className="mt-3 grid gap-3">
          {volumes.map((vol) => {
            const allVolChapters = chaptersByVolume.get(vol.number) ?? []
            const volChapters = allVolChapters.filter(matchesFilter)
            if (filter !== 'all' && volChapters.length === 0) return null
            const volActiveCount = allVolChapters.filter((c) => activeChapterSet.has(c.chapter)).length
            return (
              <div key={vol.number} className="rounded-md border border-line/80 bg-surface-2/40 p-3">
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2 text-caption">
                  <span className="font-medium text-ink">
                    第 {vol.number} 卷 <span className="font-normal text-muted">· 第 {vol.start}–{vol.end} 章</span>
                  </span>
                  <div className="flex flex-wrap items-center gap-2.5 tabular-nums text-[11px] text-muted">
                    {volActiveCount > 0 && <span className="font-medium text-primary">进行中 {volActiveCount}</span>}
                    <span>已改 {vol.changedCount}/{vol.chapterCount}</span>
                    {vol.findingCount > 0 && <span className="font-medium text-warning">问题 {vol.findingCount}</span>}
                  </div>
                </div>
                <div className="grid grid-cols-5 gap-1.5 sm:grid-cols-10">
                  {volChapters.map((ch) => {
                    const isSelected = selectedChapter === ch.chapter
                    const isActive = activeChapterSet.has(ch.chapter)
                    const stateLabel = CHAPTER_STATE_META[ch.state]?.label ?? ch.state
                    const delta = ch.afterChars - ch.beforeChars
                    const showTargetDot = !isActive && ch.targeted && counts.targeted < counts.all
                    const tooltip = [
                      `第 ${ch.chapter} 章`,
                      `状态：${stateLabel}${isActive ? '（执行中）' : ''}`,
                      ch.changed ? `已修改（${ch.changeCount || 1} 处，${formatDelta(delta)}）` : null,
                      ch.findingCount > 0 ? `问题 ${ch.findingCount} 项` : null,
                      showTargetDot ? '本轮局部涉及' : null,
                    ].filter(Boolean).join(' · ')
                    return (
                      <button
                        key={ch.chapter}
                        type="button"
                        data-chapter-tile={ch.chapter}
                        title={tooltip}
                        aria-label={tooltip}
                        aria-pressed={isSelected}
                        onClick={() => onSelectChapter(ch.chapter)}
                        className={cn(
                          'relative flex h-9 items-center justify-center rounded-sm border text-caption tabular-nums transition-[transform,border-color,background-color,box-shadow] duration-150 hover:-translate-y-px hover:shadow-card active:scale-[0.97]',
                          chapterTileStyle(ch, isActive),
                          isSelected && 'ring-2 ring-primary ring-offset-1 ring-offset-surface',
                        )}
                      >
                        <span>{ch.chapter}</span>
                        {isActive && (
                          <span className="absolute right-1 top-1 size-1.5 animate-pulse rounded-full bg-g-blue" aria-hidden />
                        )}
                        {showTargetDot && (
                          <span className="absolute right-1 top-1 size-1.5 rounded-full bg-g-yellow" aria-hidden />
                        )}
                        {ch.changed && ch.changeCount > 0 && (
                          <span className="absolute bottom-0.5 right-1 text-[9px] leading-none opacity-75" aria-hidden>
                            {ch.changeCount > 9 ? '9+' : ch.changeCount}
                          </span>
                        )}
                      </button>
                    )
                  })}
                </div>
              </div>
            )
          })}
          {filter !== 'all' && chapters.every((ch) => !matchesFilter(ch)) && (
            <p className="py-4 text-center text-caption text-muted">当前筛选下没有符合条件的章节。</p>
          )}
        </div>
      </div>
    </div>
  )
}

/* ---------------- Revision Milestone Timeline ---------------- */

const EVENT_DOT: Record<Tone, string> = {
  neutral: 'bg-line-strong',
  primary: 'bg-g-blue',
  success: 'bg-g-green',
  warning: 'bg-g-yellow',
  danger: 'bg-g-red',
}

function RevisionTimelineSection({ timeline }: { timeline: RevisionVisualSnapshot['timeline'] }) {
  if (!timeline.events.length) return null
  const latest = describeTimelineEvent(timeline.events[timeline.events.length - 1])
  const ordered = [...timeline.events].reverse()
  return (
    <div className="mt-4 rounded-lg border border-line bg-surface px-4 py-3">
      <Disclosure
        title={(
          <span className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span>修订动态时间线（{timeline.totalEvents} 条）</span>
            <span className="text-caption font-normal text-muted">最新：{latest.title}</span>
          </span>
        )}
      >
        <div className="grid gap-3 pt-1">
          {timeline.countQuality === 'inferred' && (
            <p className="text-caption text-muted">该任务启动于可视化升级前，以下里程碑由已落盘批次与台账记录实时推导。</p>
          )}
          {timeline.truncated && (
            <p className="text-caption text-muted">共产生 {timeline.totalEvents} 条记录，以下展示最近 {timeline.events.length} 条。</p>
          )}
          <ol className="relative ml-2 border-l border-line pl-4">
            {ordered.map((ev, index) => {
              const info = describeTimelineEvent(ev)
              return (
                <li key={`${ev.progressSeq}-${ev.type}-${ev.node}-${index}`} className="relative pb-3 last:pb-0">
                  <span
                    aria-hidden
                    className={cn('absolute -left-[21px] top-1.5 size-2.5 rounded-full ring-4 ring-surface', EVENT_DOT[info.tone])}
                  />
                  <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
                    <span className="text-body font-medium text-ink">{info.title}</span>
                    <span className="inline-flex items-center gap-1 text-[11px] tabular-nums text-muted">
                      <Clock className="size-3" aria-hidden />
                      {ev.at ? formatDateTime(ev.at) : '已记录'}
                    </span>
                  </div>
                  {info.detail && <p className="mt-0.5 text-caption text-body">{info.detail}</p>}
                </li>
              )
            })}
          </ol>
        </div>
      </Disclosure>
    </div>
  )
}

/* ---------------- On-Demand Chapter Inspector Drawer ---------------- */

function RevisionChapterDrawer({
  jobId,
  runId,
  chapter,
  refreshKey,
  onClose,
}: {
  jobId: string
  runId: string
  chapter: number | null
  refreshKey: string
  onClose: () => void
}) {
  const [detail, setDetail] = useState<RevisionChapterDetail | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const reqIdRef = useRef(0)

  useEffect(() => {
    if (chapter === null) {
      setDetail(null)
      setError(null)
      return
    }
    const reqId = ++reqIdRef.current
    const controller = new AbortController()
    setLoading(true)
    setError(null)
    void api.getRevisionChapterDetail(jobId, runId, chapter, controller.signal)
      .then((res) => {
        if (reqId === reqIdRef.current) setDetail(res)
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || reqId !== reqIdRef.current) return
        setError(messageOf(err, '无法读取该章的修订详情。'))
      })
      .finally(() => {
        if (reqId === reqIdRef.current) setLoading(false)
      })
    return () => controller.abort()
  }, [jobId, runId, chapter, refreshKey])

  const stateMeta = detail ? CHAPTER_STATE_META[detail.state] : null

  return (
    <Drawer
      open={chapter !== null}
      onClose={onClose}
      title={chapter !== null ? `第 ${chapter} 章修订详情` : '章节详情'}
      description={detail ? `${detail.currentTitle || detail.originalTitle || '未命名章节'}${detail.volume ? ` · 第 ${detail.volume} 卷` : ''} · ${DIFF_BASIS_LABEL[detail.diffBasis]}` : undefined}
    >
      {loading && !detail && <Thinking label="正在读取本章修订记录与对照…" />}
      {error && <Alert tone="danger">{error}</Alert>}
      {detail && (
        <div className="grid gap-4">
          {/* Status & size delta */}
          <div className="flex flex-wrap items-center gap-2">
            {stateMeta && <Badge tone={stateMeta.tone}>{stateMeta.label}</Badge>}
            {detail.active && <Badge tone="primary" dot live>正在处理</Badge>}
            {detail.targeted && <Badge tone="neutral">本轮范围</Badge>}
            <span className="ml-auto text-caption tabular-nums text-muted">
              {formatNumber(detail.beforeChars)} → {formatNumber(detail.afterChars)} 字（{formatDelta(detail.charDelta)}）
            </span>
          </div>

          {detail.titleChanged && (
            <div className="rounded-md border border-line bg-surface-2 px-3 py-2 text-caption">
              <span className="font-medium text-ink">章名已调整：</span>
              <span className="text-muted line-through">{detail.originalTitle}</span>
              <span className="mx-1.5 text-muted">→</span>
              <span className="font-medium text-ink">{detail.currentTitle}</span>
            </div>
          )}

          {/* Source defects */}
          {detail.sourceDefects.length > 0 && (
            <Alert tone="danger" title="原文存在缺损">
              本章{detail.sourceDefects.map((d) => (d.field === 'title' ? '标题' : '正文')).join('、')}存在缺损，需先补充原文后继续修订。
            </Alert>
          )}

          {/* Findings */}
          {detail.findings.length > 0 && (
            <section className="grid gap-2">
              <h4 className="flex items-center gap-1.5 text-body font-medium text-ink">
                <AlertTriangle className="size-4 text-warning" aria-hidden />
                审校发现与待核实（{detail.findings.length}）
              </h4>
              <ul className="grid gap-2">
                {detail.findings.map((f, i) => {
                  const pMeta = PRIORITY_META[f.priority] ?? { label: f.priority, tone: 'neutral' as Tone }
                  return (
                    <li key={i} className="rounded-md border border-line bg-surface-2/60 p-3 text-caption">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge tone={pMeta.tone}>{f.priority}</Badge>
                        <span className="text-muted">{f.origin}</span>
                        {f.pendingVerification && <Tag className="h-5 text-[11px]">待复核</Tag>}
                      </div>
                      <p className="mt-1.5 text-body text-ink">{f.problem}</p>
                      {f.quote && <blockquote className="mt-1 border-l-2 border-line-strong pl-2.5 text-muted">「{f.quote}」</blockquote>}
                    </li>
                  )
                })}
              </ul>
            </section>
          )}

          {/* Repair reviews */}
          {detail.repairReviews.length > 0 && (
            <section className="grid gap-2">
              <h4 className="text-body font-medium text-ink">返修复核记录（{detail.repairReviews.length}）</h4>
              <ul className="grid gap-2">
                {detail.repairReviews.map((r, i) => (
                  <li key={i} className="rounded-md border border-line bg-surface-2/60 p-3 text-caption">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Badge tone={r.status === 'fixed' ? 'success' : 'warning'}>
                        {r.status === 'fixed' ? '已修通过' : '待核实'}
                      </Badge>
                      <span className="text-muted">{r.priority}</span>
                    </div>
                    <p className="mt-1 text-body text-ink">{r.problem}</p>
                    <p className="mt-0.5 text-muted">{r.reason}</p>
                    {r.proof?.quote && <blockquote className="mt-1 border-l-2 border-line-strong pl-2.5 text-muted">「{r.proof.quote}」</blockquote>}
                  </li>
                ))}
              </ul>
            </section>
          )}

          {/* Validation pending */}
          {detail.validationPending.length > 0 && (
            <section className="grid gap-2">
              <h4 className="text-body font-medium text-ink">容错待复核（{detail.validationPending.length}）</h4>
              <ul className="grid gap-2">
                {detail.validationPending.map((item, i) => (
                  <li key={i} className="rounded-md border border-warning/40 bg-warning-soft/50 p-3 text-caption text-body">
                    <p className="font-medium text-ink">{item.reason || '待人工核实'}</p>
                    {item.anchor && <p className="mt-1 text-muted">锚点：「{item.anchor}」</p>}
                  </li>
                ))}
              </ul>
            </section>
          )}

          {/* Ledger decisions touching this chapter */}
          {detail.decisions.length > 0 && (
            <section className="grid gap-2">
              <h4 className="flex items-center gap-1.5 text-body font-medium text-ink">
                <BookOpenCheck className="size-4 text-primary" aria-hidden />
                涉及的台账裁决（{detail.decisions.length}）
              </h4>
              <ul className="grid gap-2">
                {detail.decisions.map((d) => {
                  const dm = DECISION_LABEL[d.decision] ?? { label: d.decision, tone: 'neutral' as Tone }
                  return (
                    <li key={d.id} className="rounded-md border border-line bg-surface p-3 text-caption">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge tone={dm.tone}>{dm.label}</Badge>
                        <span className="font-mono text-[11px] text-muted">{d.id}</span>
                      </div>
                      <p className="mt-1.5 text-body text-ink">{d.reason}</p>
                      {d.quote && <blockquote className="mt-1 border-l-2 border-line-strong pl-2.5 text-muted">「{d.quote}」</blockquote>}
                    </li>
                  )
                })}
              </ul>
            </section>
          )}

          {/* Edit change logs */}
          {detail.changes.length > 0 && (
            <section className="grid gap-2">
              <h4 className="flex items-center gap-1.5 text-body font-medium text-ink">
                <Sparkles className="size-4 text-primary" aria-hidden />
                改稿说明（{detail.changes.length}）
              </h4>
              <ul className="grid gap-1.5 text-caption">
                {detail.changes.map((c, i) => (
                  <li key={i} className="flex items-start gap-2 rounded-md bg-surface-2/60 px-3 py-2 text-body">
                    <CheckCircle2 className="mt-0.5 size-3.5 shrink-0 text-success" aria-hidden />
                    <span>
                      <span className="font-medium text-ink">{c.field === 'title' ? '章名' : '正文'}：</span>
                      {c.reason}
                    </span>
                  </li>
                ))}
              </ul>
            </section>
          )}

          {/* Bounded diff preview */}
          {detail.diffPreview.hunks.length > 0 ? (
            <section className="grid gap-2">
              <div className="flex items-baseline justify-between gap-2">
                <h4 className="text-body font-medium text-ink">改动片段对照</h4>
                <span className="text-[11px] text-muted">
                  {detail.diffPreview.truncated
                    ? `共 ${detail.diffPreview.totalHunks} 处，展示前 ${detail.diffPreview.hunks.length} 处`
                    : `共 ${detail.diffPreview.hunks.length} 处变更`}
                </span>
              </div>
              <div className="grid gap-2.5">
                {detail.diffPreview.hunks.map((hunk, idx) => (
                  <div key={`${hunk.kind}-${hunk.beforeStart}-${hunk.afterStart}-${idx}`} className="grid gap-1.5 rounded-md border border-line bg-surface p-2.5 text-caption">
                    {hunk.before && (
                      <div className="rounded-sm bg-danger-soft/65 px-2.5 py-1.5 text-body">
                        <span className="mr-1.5 font-medium text-danger">改前</span>
                        <span className="whitespace-pre-wrap break-words">{hunk.before}</span>
                      </div>
                    )}
                    {hunk.after && (
                      <div className="rounded-sm bg-success-soft/75 px-2.5 py-1.5 text-body">
                        <span className="mr-1.5 font-medium text-success">改后</span>
                        <span className="whitespace-pre-wrap break-words">{hunk.after}</span>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </section>
          ) : (
            !detail.changes.length && !detail.findings.length && !detail.decisions.length && (
              <p className="py-4 text-center text-caption text-muted">
                {detail.changed ? '本章已发生改动，可下载完整改稿记录核对。' : '本章目前尚未产生修改或待核实问题。'}
              </p>
            )
          )}
        </div>
      )}
    </Drawer>
  )
}

/* ---------------- Main Exported Visual Workbench ---------------- */

export default function RevisionWorkbench({
  jobId,
  run,
  visual,
  stageLabelText,
  pendingPause,
}: {
  jobId: string
  run: RevisionRun
  visual: RevisionVisualSnapshot | null
  stageLabelText: string
  pendingPause: boolean
}) {
  const [selectedChapter, setSelectedChapter] = useState<number | null>(null)

  useEffect(() => {
    setSelectedChapter(null)
  }, [jobId, run.id])

  const detailRefreshKey = `${visual?.progressSeq ?? run.progressSeq ?? 0}:${visual?.liveSeq ?? 0}`

  return (
    <div className="grid" data-revision-workbench="">
      <RevisionDualProgress
        run={run}
        visual={visual}
        stageLabelText={stageLabelText}
        pendingPause={pendingPause}
      />
      <AnimatePresence initial={false}>
        {visual && (
          <motion.div
            key={visual.runId}
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.22, ease: EASE_OUT }}
          >
            <RevisionTopologyGraph visual={visual} />
            {visual.chapters.length > 0 && (
              <RevisionChapterMatrix
                run={run}
                visual={visual}
                selectedChapter={selectedChapter}
                onSelectChapter={setSelectedChapter}
              />
            )}
            <RevisionTimelineSection timeline={visual.timeline} />
          </motion.div>
        )}
      </AnimatePresence>
      <RevisionChapterDrawer
        jobId={jobId}
        runId={run.id}
        chapter={selectedChapter}
        refreshKey={detailRefreshKey}
        onClose={() => setSelectedChapter(null)}
      />
    </div>
  )
}
