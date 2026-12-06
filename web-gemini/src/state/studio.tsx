import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { api } from '../lib/api'
import { jobStatusMeta } from '../lib/format'
import { navigate } from '../lib/router'
import type {
  CanonicalFacts,
  ChapterRecord,
  JobRecord,
  LLMConfig,
  RepairLogEntry,
  SSELogItem,
} from '../lib/types'

/**
 * Global studio state: job list, selected job, its chapters/facts and the live SSE stream.
 * Pages read everything through `useStudio()` – no prop drilling.
 */

export type ServiceState = 'checking' | 'online' | 'offline'

export interface ConceptPrefill {
  title?: string
  premise?: string
  genre?: string
  hotspotContext?: unknown
}

export interface ExtendPayload {
  addChapters?: number
  addWords?: number
  targetTotalWords?: number
  direction?: string
  finalizeBook?: boolean
  memeLevel?: string
  memeSourceMode?: string
}

export interface StudioValue {
  service: ServiceState
  jobs: JobRecord[]
  activeJobId: string | null
  /** Full record of the selected job (falls back to the list entry while loading). */
  activeJob: JobRecord | null
  chapters: ChapterRecord[]
  facts: CanonicalFacts | null
  repairLogs: RepairLogEntry[]
  sseLogs: SSELogItem[]
  sseConnected: boolean

  selectJob: (jobId: string | null) => void
  refreshJobs: () => Promise<void>
  loadJobDetails: (jobId: string, options?: { afterEvent?: boolean }) => Promise<void>
  mergeJob: (job: JobRecord) => void
  clearLogs: () => void

  /** Registers a new job and selects it for its first action. */
  onJobCreated: (job: JobRecord, destination?: 'monitor' | 'evaluation') => void
  updateJobConfig: (jobId: string, llmConfig: Partial<LLMConfig>) => Promise<void>
  resumeJob: (
    jobId: string,
    llmConfig?: Partial<LLMConfig>,
  ) => Promise<{ quotaPending?: { retryAt?: string }; quotaUncertain?: { retryAt?: string; reason?: string } }>
  pauseJob: (jobId: string) => Promise<void>
  extendJob: (jobId: string, payload: ExtendPayload) => Promise<void>
  replaceChapter: (jobId: string, chapter: ChapterRecord) => void

  /** Hotspot → Create hand-off. */
  prefill: ConceptPrefill | null
  sendConceptToCreate: (concept: ConceptPrefill) => void
  consumePrefill: () => void
}

const StudioContext = createContext<StudioValue | null>(null)

export function useStudio(): StudioValue {
  const value = useContext(StudioContext)
  if (!value) throw new Error('useStudio must be used inside <StudioProvider>')
  return value
}

const ACTIVE_JOB_STORAGE_KEY = 'novel_forge_active_job_id'
const SNAPSHOT_RETRY_DELAYS_MS = [1000, 2000, 4000, 8000, 15000]

type DetailsFlight = {
  gen: number
  promise: Promise<boolean>
  trailing: boolean
  trailingPromise: Promise<boolean> | null
  resolveTrailing: ((ok: boolean) => void) | null
}

interface ActiveDetailState {
  jobId: string | null
  gen: number
  job: JobRecord | null
  jobSeq: number
  chapters: ChapterRecord[]
  facts: CanonicalFacts | null
  factsSeq: number
  factsUpdatedAt?: string
  repairLogs: RepairLogEntry[]
}

interface JobListWatermark {
  updatedAt?: string
  liveSeq: number
  job: JobRecord
}

interface SavedChapterEntry {
  chapter: ChapterRecord
  eventSeq: number
}

function isNewerOrEqualTimestamp(incoming?: string, existing?: string): boolean {
  return !existing || !incoming || incoming >= existing
}

function isStrictlyNewerTimestamp(incoming?: string, existing?: string): boolean {
  return Boolean(incoming && existing && incoming > existing)
}

function isStrictlyOlderChapter(incoming: ChapterRecord, existing: ChapterRecord): boolean {
  if (incoming.version && existing.version && incoming.version === existing.version) return false
  return Boolean(incoming.updatedAt && existing.updatedAt && incoming.updatedAt < existing.updatedAt)
}

function pickLatestChapter(candidates: Array<ChapterRecord | undefined>): ChapterRecord | undefined {
  let winner: ChapterRecord | undefined
  for (const item of candidates) {
    if (!item) continue
    if (!winner) {
      winner = item
      continue
    }
    if (isStrictlyOlderChapter(winner, item)) {
      winner = item
    }
  }
  return winner
}

const SSE_EVENTS = [
  'snapshot',
  'job:stage',
  'job:progress',
  'chapter:started',
  'chapter:repair_started',
  'chapter:repaired',
  'facts:updated',
  'chapter:completed',
  'job:log',
  'job:paused',
  'job:error',
  'job:completed',
] as const

const RELOAD_ON = new Set(['job:stage', 'job:progress', 'chapter:completed', 'chapter:repaired', 'job:completed', 'job:error', 'job:paused'])

const STAGE_LABELS: Record<string, string> = {
  topic_selection: '构建选题',
  book_plan: '全书规划',
  chapter_outlines: '分章细纲',
  outline_patch: '局部章纲替换',
  chapter_writing: '章节撰写',
  chapter_verify: '章节审校',
  style_patch: '句级风格快修',
  fact_patch: '局部事实补丁',
  seam_patch: '章首接缝补丁',
  word_adjust: '字数校准',
  chapter_retitle: '章节标题重写',
  chapter_repair: '章节返修',
  fact_extraction: '事实提取',
  arc_archive: '单元归档',
  drift_patch: '单元纠偏回修',
  volume_archive: '卷摘要归档',
  full_audit: '全书终审',
  completed: '已完成',
}

function formatSseMessage(type: string, data: Record<string, unknown>): string {
  if (type === 'snapshot' && data.job && typeof data.job === 'object') {
    const j = data.job as JobRecord
    return `已同步最新进度：${j.title || j.id}（${jobStatusMeta(j.status).label}）`
  }
  if (type === 'job:log' && data.log && typeof data.log === 'object') {
    const l = data.log as { message?: string; stage?: string }
    return l.message || `${STAGE_LABELS[l.stage || ''] || '工作台'}进度更新`
  }
  if (type === 'chapter:started') return `开始创作第 ${data.chapterNumber}/${data.totalChapters} 章：${data.title || ''}`
  if (type === 'chapter:completed') {
    const ch = (data.chapter ?? {}) as { chapterNumber?: number; title?: string; wordCount?: number }
    return `第 ${ch.chapterNumber} 章《${ch.title || ''}》完成审校并入库（${ch.wordCount ?? 0} 字）`
  }
  if (type === 'chapter:repair_started') return `第 ${data.chapterNumber} 章触发自动修复（第 ${data.attempt}/${data.maxRetries} 次）`
  if (type === 'chapter:repaired') return `第 ${data.chapterNumber} 章修复完成：${data.resolved ? '已通过重审' : '仍有待处理问题'}`
  if (type === 'facts:updated') return `第 ${data.chapterNumber} 章事实已写入事实库`
  if (type === 'job:stage' || type === 'job:progress') {
    const stageKey = typeof data.stage === 'string' ? data.stage : ''
    return `阶段：${STAGE_LABELS[stageKey] || stageKey}（${data.progress ?? 0}%）`
  }
  if (type === 'job:completed') return '全书创作与终审全部完成'
  if (type === 'job:paused') return '任务已暂停并保存检查点'
  if (type === 'job:error') {
    const e = data.error
    const msg = e && typeof e === 'object' ? (e as { message?: string }).message || JSON.stringify(e) : String(e || '未知错误')
    return `任务异常：${msg}`
  }
  if (typeof data.message === 'string') return data.message
  return JSON.stringify(data)
}

export function StudioProvider({ children }: { children: ReactNode }) {
  const [service, setService] = useState<ServiceState>('checking')
  const [jobs, setJobs] = useState<JobRecord[]>([])
  const [activeJobId, setActiveJobId] = useState<string | null>(() => localStorage.getItem(ACTIVE_JOB_STORAGE_KEY))
  const [selectionTick, setSelectionTick] = useState(0)
  const selectedId = useRef(activeJobId)
  const selectionGen = useRef(0)
  const mountToken = useRef(0)
  const jobListWatermarks = useRef<Map<string, JobListWatermark>>(new Map())
  const chapterSaveSeq = useRef(0)
  const jobsSeq = useRef(0)
  const detailsFlights = useRef<Map<string, DetailsFlight>>(new Map())
  const latestSavedChapters = useRef<Map<string, SavedChapterEntry>>(new Map())
  const appliedRef = useRef<{
    jobId: string | null
    gen: number
    updatedAt?: string
    factsUpdatedAt?: string
    jobSeq: number
    factsSeq: number
  }>({
    jobId: activeJobId,
    gen: 0,
    updatedAt: undefined,
    factsUpdatedAt: undefined,
    jobSeq: 0,
    factsSeq: 0,
  })
  const [detail, setDetail] = useState<ActiveDetailState>(() => ({
    jobId: activeJobId,
    gen: 0,
    job: null,
    jobSeq: 0,
    chapters: [],
    facts: null,
    factsSeq: 0,
    factsUpdatedAt: undefined,
    repairLogs: [],
  }))
  const detailRef = useRef(detail)
  detailRef.current = detail
  const [sseLogs, setSseLogs] = useState<SSELogItem[]>([])
  const [sseConnected, setSseConnected] = useState(false)
  const [prefill, setPrefill] = useState<ConceptPrefill | null>(null)

  useEffect(() => () => {
    mountToken.current += 1
    detailsFlights.current.clear()
  }, [])

  const recordLiveJobWatermark = useCallback((job: JobRecord): boolean => {
    const prev = jobListWatermarks.current.get(job.id)
    if (prev?.updatedAt && !isNewerOrEqualTimestamp(job.updatedAt, prev.updatedAt)) {
      return false
    }
    jobListWatermarks.current.set(job.id, {
      updatedAt: job.updatedAt ?? prev?.updatedAt,
      liveSeq: (prev?.liveSeq ?? 0) + 1,
      job,
    })
    return true
  }, [])

  const acceptFetchedJobForList = useCallback((job: JobRecord, startLiveSeq: number): { accepted: boolean; hadNewerLive: boolean; latestJob?: JobRecord } => {
    const prev = jobListWatermarks.current.get(job.id)
    const hadNewerLive = (prev?.liveSeq ?? 0) > startLiveSeq
    const accepted = !prev?.updatedAt || (hadNewerLive
      ? isStrictlyNewerTimestamp(job.updatedAt, prev.updatedAt)
      : isNewerOrEqualTimestamp(job.updatedAt, prev.updatedAt))
    if (accepted && isNewerOrEqualTimestamp(job.updatedAt, prev?.updatedAt)) {
      jobListWatermarks.current.set(job.id, {
        updatedAt: job.updatedAt ?? prev?.updatedAt,
        liveSeq: prev?.liveSeq ?? 0,
        job,
      })
    }
    return { accepted, hadNewerLive, latestJob: accepted ? job : prev?.job }
  }, [])

  const selectJob = useCallback((jobId: string | null) => {
    if (selectedId.current === jobId) return
    const nextGen = selectionGen.current + 1
    selectionGen.current = nextGen
    selectedId.current = jobId
    latestSavedChapters.current.clear()
    appliedRef.current = {
      jobId,
      gen: nextGen,
      updatedAt: undefined,
      factsUpdatedAt: undefined,
      jobSeq: 0,
      factsSeq: 0,
    }
    setSelectionTick(nextGen)
    setActiveJobId(jobId)
    setDetail({
      jobId,
      gen: nextGen,
      job: null,
      jobSeq: 0,
      chapters: [],
      facts: null,
      factsSeq: 0,
      factsUpdatedAt: undefined,
      repairLogs: [],
    })
    setSseLogs([])
  }, [])

  const mergeJob = useCallback((job: JobRecord) => {
    const cur = appliedRef.current
    if (cur.jobId === job.id && isNewerOrEqualTimestamp(job.updatedAt, cur.updatedAt)) {
      cur.updatedAt = job.updatedAt ?? cur.updatedAt
      cur.jobSeq += 1
      const nextJobSeq = cur.jobSeq
      setDetail((prev) => {
        if (prev.jobId !== job.id || prev.gen !== cur.gen) return prev
        if (prev.job && prev.job.id === job.id && !isNewerOrEqualTimestamp(job.updatedAt, prev.job.updatedAt)) {
          return prev
        }
        return { ...prev, job, jobSeq: Math.max(prev.jobSeq, nextJobSeq) }
      })
    }
    if (recordLiveJobWatermark(job)) {
      setJobs((prev) => prev.map((j) => (
        j.id === job.id && isNewerOrEqualTimestamp(job.updatedAt, j.updatedAt) ? job : j
      )))
    }
  }, [recordLiveJobWatermark])

  const refreshJobs = useCallback(async () => {
    const seq = ++jobsSeq.current
    const startLiveSeqById = new Map<string, number>()
    jobListWatermarks.current.forEach((wm, id) => { startLiveSeqById.set(id, wm.liveSeq) })
    try {
      const res = await api.listJobs()
      if (seq !== jobsSeq.current) return
      const list = Array.isArray(res.jobs) ? res.jobs : []
      const decisions = new Map<string, { accepted: boolean; hadNewerLive: boolean; latestJob?: JobRecord }>()
      for (const item of list) {
        decisions.set(item.id, acceptFetchedJobForList(item, startLiveSeqById.get(item.id) ?? 0))
      }
      setJobs((prev) => {
        const prevById = new Map(prev.map((j) => [j.id, j]))
        return list.map((item) => {
          const existing = prevById.get(item.id)
          const dec = decisions.get(item.id)
          const baseline = existing && dec?.latestJob
            ? (isStrictlyNewerTimestamp(dec.latestJob.updatedAt, existing.updatedAt) ? dec.latestJob : existing)
            : (existing ?? dec?.latestJob)
          if (!dec?.accepted) return baseline ?? item
          if (!baseline) return item
          if (dec.hadNewerLive && !isStrictlyNewerTimestamp(item.updatedAt, baseline.updatedAt)) return baseline
          return isNewerOrEqualTimestamp(item.updatedAt, baseline.updatedAt) ? item : baseline
        })
      })
      setService('online')
      const prev = selectedId.current
      if (!prev || !list.some((j) => j.id === prev)) {
        const preferred = list.find((j) => j.status === 'running')
          ?? list.find((j) => j.status === 'paused' || j.status === 'interrupted')
          ?? list[0]
        selectJob(preferred?.id ?? null)
      }
    } catch {
      if (seq === jobsSeq.current) setService('offline')
    }
  }, [selectJob, acceptFetchedJobForList])

  const fetchJobDetails = useCallback((jobId: string, options?: { afterEvent?: boolean }): Promise<boolean> => {
    const gen = selectionGen.current
    const afterEvent = options?.afterEvent ?? true
    const existing = detailsFlights.current.get(jobId)
    if (existing && existing.gen === gen) {
      if (!afterEvent) return existing.promise
      existing.trailing = true
      if (!existing.trailingPromise) {
        existing.trailingPromise = new Promise<boolean>((resolve) => {
          existing.resolveTrailing = resolve
        })
      }
      return existing.trailingPromise
    }

    const startFlight = (targetGen: number): Promise<boolean> => {
      const flightMount = mountToken.current
      const cur = appliedRef.current
      const sameSlice = cur.jobId === jobId && cur.gen === targetGen
      const startJobSeq = sameSlice ? cur.jobSeq : 0
      const startFactsSeq = sameSlice ? cur.factsSeq : 0
      const startLiveSeq = jobListWatermarks.current.get(jobId)?.liveSeq ?? 0
      const startChapterSaveSeq = chapterSaveSeq.current
      const flight: DetailsFlight = {
        gen: targetGen,
        promise: Promise.resolve(false),
        trailing: false,
        trailingPromise: null,
        resolveTrailing: null,
      }
      flight.promise = (async () => {
        let ok = false
        try {
          const res = await api.getJob(jobId)
          ok = true
          if (mountToken.current !== flightMount) return ok
          if (selectedId.current !== jobId || selectionGen.current !== targetGen) return ok
          if (res.job) {
            const { accepted, hadNewerLive } = acceptFetchedJobForList(res.job, startLiveSeq)
            if (accepted) {
              setJobs((prev) => prev.map((j) => {
                if (j.id !== res.job.id) return j
                if (hadNewerLive && !isStrictlyNewerTimestamp(res.job.updatedAt, j.updatedAt)) return j
                return isNewerOrEqualTimestamp(res.job.updatedAt, j.updatedAt) ? res.job : j
              }))
            }
            const liveCur = appliedRef.current
            if (liveCur.jobId === jobId && liveCur.gen === targetGen) {
              const hasNewer = liveCur.jobSeq > startJobSeq
              const acceptJob = !liveCur.updatedAt || (hasNewer
                ? isStrictlyNewerTimestamp(res.job.updatedAt, liveCur.updatedAt)
                : isNewerOrEqualTimestamp(res.job.updatedAt, liveCur.updatedAt))
              if (acceptJob && res.job.updatedAt) {
                liveCur.updatedAt = res.job.updatedAt
              }
              const hasNewerFacts = liveCur.factsSeq > startFactsSeq
              const acceptFacts = acceptJob && (hasNewerFacts
                ? isStrictlyNewerTimestamp(res.job.updatedAt, liveCur.factsUpdatedAt)
                : isNewerOrEqualTimestamp(res.job.updatedAt, liveCur.factsUpdatedAt))
              if (acceptFacts && res.job.updatedAt) {
                liveCur.factsUpdatedAt = res.job.updatedAt
              }
            }
          }
          setDetail((prev) => {
            if (prev.jobId !== jobId || prev.gen !== targetGen) return prev
            const hasNewerEventSinceStart = prev.jobSeq > startJobSeq
            const canApplyJob = Boolean(
              res.job && (
                !prev.job
                || prev.job.id !== res.job.id
                || (hasNewerEventSinceStart
                  ? isStrictlyNewerTimestamp(res.job.updatedAt, prev.job.updatedAt)
                  : isNewerOrEqualTimestamp(res.job.updatedAt, prev.job.updatedAt))
              ),
            )
            const nextJob = canApplyJob && res.job ? res.job : prev.job
            const hasNewerFactsSinceStart = prev.factsSeq > startFactsSeq
            const canApplyFacts = Boolean(
              canApplyJob && res.job && (
                hasNewerFactsSinceStart
                  ? isStrictlyNewerTimestamp(res.job.updatedAt, prev.factsUpdatedAt)
                  : isNewerOrEqualTimestamp(res.job.updatedAt, prev.factsUpdatedAt)
              ),
            )
            const nextFacts = canApplyFacts ? (res.job?.canonicalFacts ?? null) : prev.facts
            const nextFactsUpdatedAt = canApplyFacts ? (res.job?.updatedAt ?? prev.factsUpdatedAt) : prev.factsUpdatedAt
            const nextRepairLogs = canApplyJob ? (res.job?.repairLogs ?? []) : prev.repairLogs
            let nextChapters = prev.chapters
            if (Array.isArray(res.chapters)) {
              const prevByNum = new Map(prev.chapters.map((c) => [c.chapterNumber, c]))
              nextChapters = res.chapters.map((ch) => {
                const savedKey = `${jobId}:${ch.chapterNumber}`
                const savedEntry = latestSavedChapters.current.get(savedKey)
                const existingCh = prevByNum.get(ch.chapterNumber)
                const saved = savedEntry?.chapter
                let winner = pickLatestChapter([ch, existingCh, saved]) ?? ch
                if (
                  savedEntry
                  && saved
                  && savedEntry.eventSeq > startChapterSaveSeq
                  && ch.version !== saved.version
                  && ch.updatedAt
                  && saved.updatedAt
                  && ch.updatedAt === saved.updatedAt
                  && (!existingCh || !isStrictlyNewerTimestamp(existingCh.updatedAt, saved.updatedAt))
                ) {
                  winner = saved
                }
                if (saved && (
                  (saved.version && ch.version === saved.version)
                  || (ch.updatedAt && saved.updatedAt && ch.updatedAt > saved.updatedAt)
                )) {
                  latestSavedChapters.current.delete(savedKey)
                }
                return winner
              })
            }
            return {
              ...prev,
              job: nextJob,
              chapters: nextChapters,
              facts: nextFacts,
              factsUpdatedAt: nextFactsUpdatedAt,
              repairLogs: nextRepairLogs,
            }
          })
        } catch {
          ok = false
        } finally {
          if (detailsFlights.current.get(jobId) === flight) {
            detailsFlights.current.delete(jobId)
          }
          if (flight.trailing) {
            const resolveTrailing = flight.resolveTrailing
            if (mountToken.current === flightMount && selectedId.current === jobId && selectionGen.current === targetGen) {
              const nextPromise = startFlight(targetGen)
              void nextPromise.then((nextOk) => resolveTrailing?.(nextOk))
            } else {
              resolveTrailing?.(false)
            }
          }
        }
        return ok
      })()
      detailsFlights.current.set(jobId, flight)
      return flight.promise
    }

    return startFlight(gen)
  }, [acceptFetchedJobForList])

  const loadJobDetails = useCallback(async (jobId: string, options?: { afterEvent?: boolean }) => {
    await fetchJobDetails(jobId, options)
  }, [fetchJobDetails])

  // Poll job list every 30s while visible.
  useEffect(() => {
    void refreshJobs()
    const onVisible = () => { if (document.visibilityState === 'visible') void refreshJobs() }
    const timer = window.setInterval(onVisible, 30_000)
    document.addEventListener('visibilitychange', onVisible)
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisible) }
  }, [refreshJobs])

  useEffect(() => {
    if (activeJobId) {
      localStorage.setItem(ACTIVE_JOB_STORAGE_KEY, activeJobId)
      void fetchJobDetails(activeJobId, { afterEvent: false })
    } else {
      localStorage.removeItem(ACTIVE_JOB_STORAGE_KEY)
    }
  }, [activeJobId, selectionTick, fetchJobDetails])

  // SSE stream for the selected job.
  useEffect(() => {
    setSseConnected(false)
    if (!activeJobId) return
    const streamGen = selectionTick
    let active = true
    let snapshotToken = 0
    let retryTimer: number | null = null
    const clearRetry = () => {
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer)
        retryTimer = null
      }
    }
    const syncAfterSnapshot = (token: number, attempt = 0) => {
      clearRetry()
      void fetchJobDetails(activeJobId, { afterEvent: true }).then((ok) => {
        if (ok || !active || snapshotToken !== token) return
        if (selectedId.current !== activeJobId || selectionGen.current !== streamGen) return
        const delay = SNAPSHOT_RETRY_DELAYS_MS[Math.min(attempt, SNAPSHOT_RETRY_DELAYS_MS.length - 1)]
        retryTimer = window.setTimeout(() => {
          retryTimer = null
          if (!active || snapshotToken !== token) return
          if (selectedId.current !== activeJobId || selectionGen.current !== streamGen) return
          syncAfterSnapshot(token, attempt + 1)
        }, delay)
      })
    }

    const es = new EventSource(`/api/jobs/${encodeURIComponent(activeJobId)}/stream`)
    es.onopen = () => { setSseConnected(true); setService('online') }
    es.onerror = () => setSseConnected(false)

    const push = (type: string, data: Record<string, unknown>) => {
      const item: SSELogItem = {
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
        type,
        message: formatSseMessage(type, data),
        chapterNumber: typeof data.chapterNumber === 'number' ? data.chapterNumber : undefined,
        stage: typeof data.stage === 'string' ? data.stage : undefined,
        timestamp: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
      }
      setSseLogs((prev) => [item, ...prev].slice(0, 200))
    }

    const handle = (type: string, raw: string) => {
      if (!active || selectedId.current !== activeJobId || selectionGen.current !== streamGen) return
      try {
        const data = JSON.parse(raw) as Record<string, unknown>
        push(type, data)
        if (type === 'snapshot' && data.job && typeof data.job === 'object') {
          const j = data.job as JobRecord
          if (recordLiveJobWatermark(j)) {
            setJobs((prev) => prev.map((item) => (
              item.id === j.id && isNewerOrEqualTimestamp(j.updatedAt, item.updatedAt) ? j : item
            )))
          }
          const cur = appliedRef.current
          if (cur.jobId === activeJobId && cur.gen === streamGen && isNewerOrEqualTimestamp(j.updatedAt, cur.updatedAt)) {
            cur.updatedAt = j.updatedAt ?? cur.updatedAt
            cur.jobSeq += 1
            const applySnapFacts = Boolean(j.canonicalFacts && isNewerOrEqualTimestamp(j.updatedAt, cur.factsUpdatedAt))
            if (applySnapFacts) {
              cur.factsUpdatedAt = j.updatedAt ?? cur.factsUpdatedAt
              cur.factsSeq += 1
            }
            const nextJobSeq = cur.jobSeq
            const nextFactsSeq = cur.factsSeq
            const nextFactsTs = cur.factsUpdatedAt
            setDetail((prev) => {
              if (prev.jobId !== activeJobId || prev.gen !== streamGen) return prev
              if (prev.job && prev.job.id === j.id && !isNewerOrEqualTimestamp(j.updatedAt, prev.job.updatedAt)) {
                return prev
              }
              const canApplyFacts = applySnapFacts && isNewerOrEqualTimestamp(j.updatedAt, prev.factsUpdatedAt)
              return {
                ...prev,
                job: j,
                jobSeq: Math.max(prev.jobSeq, nextJobSeq),
                facts: canApplyFacts ? (j.canonicalFacts ?? null) : prev.facts,
                factsSeq: canApplyFacts ? Math.max(prev.factsSeq, nextFactsSeq) : prev.factsSeq,
                factsUpdatedAt: canApplyFacts ? (j.updatedAt ?? nextFactsTs ?? prev.factsUpdatedAt) : prev.factsUpdatedAt,
                repairLogs: Array.isArray(j.repairLogs) ? j.repairLogs : prev.repairLogs,
              }
            })
          }
          snapshotToken += 1
          syncAfterSnapshot(snapshotToken, 0)
        } else if (type === 'facts:updated' && data.canonicalFacts) {
          const nextFacts = data.canonicalFacts as CanonicalFacts
          const frameTs = typeof data.ts === 'string' && data.ts ? data.ts : undefined
          const cur = appliedRef.current
          if (
            cur.jobId === activeJobId
            && cur.gen === streamGen
            && (!frameTs || isNewerOrEqualTimestamp(frameTs, cur.factsUpdatedAt))
          ) {
            cur.factsUpdatedAt = frameTs ?? cur.factsUpdatedAt
            cur.factsSeq += 1
            const nextFactsSeq = cur.factsSeq
            setDetail((prev) => {
              if (prev.jobId !== activeJobId || prev.gen !== streamGen) return prev
              if (frameTs && !isNewerOrEqualTimestamp(frameTs, prev.factsUpdatedAt)) return prev
              return {
                ...prev,
                facts: nextFacts,
                factsSeq: Math.max(prev.factsSeq, nextFactsSeq),
                factsUpdatedAt: frameTs ?? prev.factsUpdatedAt,
              }
            })
          }
        } else if (RELOAD_ON.has(type)) {
          void fetchJobDetails(activeJobId, { afterEvent: true })
        }
      } catch {
        push(type, { message: raw })
      }
    }

    for (const ev of SSE_EVENTS) {
      es.addEventListener(ev, (e) => { if (e instanceof MessageEvent) handle(ev, e.data) })
    }
    return () => {
      active = false
      clearRetry()
      es.close()
      setSseConnected(false)
    }
  }, [activeJobId, selectionTick, fetchJobDetails, recordLiveJobWatermark])

  const onJobCreated = useCallback((job: JobRecord, destination: 'monitor' | 'evaluation' = 'monitor') => {
    jobsSeq.current += 1
    recordLiveJobWatermark(job)
    setJobs((prev) => [job, ...prev.filter((j) => j.id !== job.id)])
    selectJob(job.id)
    const cur = appliedRef.current
    if (cur.jobId === job.id) {
      cur.updatedAt = job.updatedAt
      cur.jobSeq += 1
    }
    setDetail((prev) => (prev.jobId === job.id ? { ...prev, job, jobSeq: Math.max(prev.jobSeq, cur.jobSeq) } : prev))
    setPrefill(null)
    navigate(destination)
  }, [selectJob, recordLiveJobWatermark])

  const updateJobConfig = useCallback(async (jobId: string, llmConfig: Partial<LLMConfig>) => {
    const res = await api.updateJobConfig(jobId, llmConfig)
    if (res.job) mergeJob(res.job)
    await loadJobDetails(jobId, { afterEvent: true })
  }, [mergeJob, loadJobDetails])

  const resumeJob = useCallback(async (jobId: string, llmConfig?: Partial<LLMConfig>) => {
    const res = await api.resumeJob(jobId, llmConfig)
    if (res.job) mergeJob(res.job)
    await loadJobDetails(jobId, { afterEvent: true })
    return { quotaPending: res.quotaPending, quotaUncertain: res.quotaUncertain }
  }, [mergeJob, loadJobDetails])

  const pauseJob = useCallback(async (jobId: string) => {
    const res = await api.pauseJob(jobId)
    if (res.job) mergeJob(res.job)
  }, [mergeJob])

  const extendJob = useCallback(async (jobId: string, payload: ExtendPayload) => {
    const res = await api.extendJob(jobId, payload)
    if (res.job) mergeJob(res.job)
    await loadJobDetails(jobId, { afterEvent: true })
  }, [mergeJob, loadJobDetails])

  const replaceChapter = useCallback((jobId: string, updated: ChapterRecord) => {
    if (selectedId.current !== jobId) return
    const key = `${jobId}:${updated.chapterNumber}`
    const currentDisplayed = detailRef.current.jobId === jobId
      ? detailRef.current.chapters.find((c) => c.chapterNumber === updated.chapterNumber)
      : undefined
    const prevSaved = latestSavedChapters.current.get(key)?.chapter
    const stale = Boolean(
      (currentDisplayed && isStrictlyOlderChapter(updated, currentDisplayed))
      || (prevSaved && isStrictlyOlderChapter(updated, prevSaved)),
    )
    if (!stale) {
      const eventSeq = ++chapterSaveSeq.current
      latestSavedChapters.current.set(key, { chapter: updated, eventSeq })
      setDetail((prev) => {
        if (prev.jobId !== jobId) return prev
        let changed = false
        const nextChapters = prev.chapters.map((c) => {
          if (c.chapterNumber !== updated.chapterNumber) return c
          if (isStrictlyOlderChapter(updated, c)) return c
          changed = true
          return updated
        })
        return changed ? { ...prev, chapters: nextChapters } : prev
      })
    }
    void loadJobDetails(jobId, { afterEvent: true })
  }, [loadJobDetails])

  const sendConceptToCreate = useCallback((concept: ConceptPrefill) => {
    setPrefill(concept)
    navigate('create')
  }, [])

  const jobDetail = detail.jobId === activeJobId ? detail.job : null
  const chapters = detail.jobId === activeJobId ? detail.chapters : []
  const facts = detail.jobId === activeJobId ? detail.facts : null
  const repairLogs = detail.jobId === activeJobId ? detail.repairLogs : []
  const activeJob = jobDetail?.id === activeJobId ? jobDetail : jobs.find((j) => j.id === activeJobId) ?? null

  const value = useMemo<StudioValue>(() => ({
    service, jobs, activeJobId, activeJob, chapters, facts, repairLogs, sseLogs, sseConnected,
    selectJob, refreshJobs, loadJobDetails, mergeJob, clearLogs: () => setSseLogs([]),
    onJobCreated, updateJobConfig, resumeJob, pauseJob, extendJob, replaceChapter,
    prefill, sendConceptToCreate, consumePrefill: () => setPrefill(null),
  }), [service, jobs, activeJobId, activeJob, chapters, facts, repairLogs, sseLogs, sseConnected,
    selectJob, refreshJobs, loadJobDetails, mergeJob, onJobCreated, updateJobConfig, resumeJob, pauseJob, extendJob, replaceChapter,
    prefill, sendConceptToCreate])

  return <StudioContext.Provider value={value}>{children}</StudioContext.Provider>
}
