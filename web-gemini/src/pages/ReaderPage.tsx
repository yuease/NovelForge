import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { AnimatePresence, motion, useScroll, useSpring } from 'motion/react'
import {
  AlertTriangle, ArrowLeft, ArrowRight, BookOpen, CheckCircle2, ChevronDown, Download, Edit3, FileText, Maximize2, Minimize2,
  RefreshCw, Save, Search, Type, X,
} from 'lucide-react'
import { api, ApiError } from '../lib/api'
import { cn } from '../lib/cn'
import { downloadFile } from '../lib/download'
import { COLLAPSE_MOTION, EASE_EXIT, EASE_OUT, SPRING_INDICATOR, TAB_MOTION } from '../lib/motion'
import { navigate } from '../lib/router'
import { formatNumber, messageOf } from '../lib/format'
import type { ChapterRecord, DownstreamAuditIssue, DownstreamAuditResult, DownstreamCheckState } from '../lib/types'
import { useStudio } from '../state/studio'
import {
  Alert, Badge, Button, Card, Checkbox, EmptyState, IconButton, Input, PageHeader, Segmented, Select, useToast,
} from '../components/ui'

type FontSize = 'sm' | 'md' | 'lg'
const FONT: Record<FontSize, string> = { sm: 'text-[15px] leading-[1.9]', md: 'text-[17px] leading-[2]', lg: 'text-[20px] leading-[2.05]' }
const FONT_KEY = 'novel_forge_reader_font'

const chapterHeading = (c: ChapterRecord) => (c.title && /^第\s*\d+\s*章/.test(c.title) ? c.title : `第 ${c.chapterNumber} 章 ${c.title || ''}`.trim())

interface DownstreamPanelState {
  jobId: string
  chapterNumber: number
  chapterVersion: string
  source: 'save' | 'recheck'
  check: DownstreamCheckState
  audit: DownstreamAuditResult | null
}

function extractStaleChapters(data: Record<string, unknown> | undefined): number[] {
  const details = data?.details
  const raw = Array.isArray((details as { staleChapters?: unknown } | undefined)?.staleChapters)
    ? (details as { staleChapters: unknown[] }).staleChapters
    : Array.isArray((data?.downstreamCheck as { error?: { staleChapters?: unknown[] } } | undefined)?.error?.staleChapters)
      ? ((data?.downstreamCheck as { error: { staleChapters: unknown[] } }).error.staleChapters)
      : []
  return raw.filter((n): n is number => typeof n === 'number' && Number.isFinite(n))
}

function parseServerDownstreamCheck(raw: unknown): DownstreamCheckState | null {
  if (!raw || typeof raw !== 'object') return null
  const obj = raw as Record<string, unknown>
  const status = obj.status
  const version = typeof obj.chapterVersion === 'string' ? obj.chapterVersion : null
  if (status === 'not_requested' || status === 'succeeded') {
    if (!version) return null
    return { status, chapterVersion: version, error: null }
  }
  if (status === 'failed') {
    const errObj = obj.error && typeof obj.error === 'object' ? (obj.error as Record<string, unknown>) : null
    const code = typeof errObj?.code === 'string' && errObj.code ? errObj.code : 'DOWNSTREAM_CHECK_FAILED'
    const message = typeof errObj?.message === 'string' && errObj.message ? errObj.message : '后续章节一致性检查未完成'
    const retryable = typeof errObj?.retryable === 'boolean' ? errObj.retryable : code !== 'CHAPTER_CONFLICT'
    const staleRaw = Array.isArray(errObj?.staleChapters) ? errObj.staleChapters : []
    const staleChapters = staleRaw.filter((n): n is number => typeof n === 'number' && Number.isFinite(n))
    return {
      status: 'failed',
      chapterVersion: version,
      error: { code, message, retryable, ...(staleChapters.length > 0 ? { staleChapters } : {}) },
    }
  }
  return null
}

function downstreamSlotKey(jobId: string, chapterNumber: number, chapterVersion: string): string {
  return `${jobId}:${chapterNumber}:${chapterVersion}`
}

function formatDownstreamIssue(issue: DownstreamAuditIssue): { title: string; quote?: string; suggestion?: string; severity?: string } {
  if (typeof issue === 'string') return { title: issue }
  const parts = [issue.category, issue.message].filter((v): v is string => Boolean(v && v.trim()))
  return {
    title: parts.join('：') || '发现潜在一致性问题',
    quote: issue.quote,
    suggestion: issue.suggestion,
    severity: issue.severity,
  }
}

export default function ReaderPage() {
  const { activeJob: job, chapters, replaceChapter, loadJobDetails } = useStudio()
  const toast = useToast()
  const [selectedNum, setSelectedNum] = useState(1)
  const [query, setQuery] = useState('')
  const [editing, setEditing] = useState(false)
  const [draftTitle, setDraftTitle] = useState('')
  const [draftContent, setDraftContent] = useState('')
  const [reverify, setReverify] = useState(false)
  const [recheckDownstream, setRecheckDownstream] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [conflictDetected, setConflictDetected] = useState(false)
  const [conflictLatest, setConflictLatest] = useState<ChapterRecord | null>(null)
  const [syncingConflict, setSyncingConflict] = useState(false)
  const [downstreamByKey, setDownstreamByKey] = useState<Map<string, DownstreamPanelState>>(() => new Map())
  const [recheckingDownstream, setRecheckingDownstream] = useState(false)
  const [fontSize, setFontSize] = useState<FontSize>(() => (localStorage.getItem(FONT_KEY) as FontSize) || 'md')
  const [focus, setFocus] = useState(false)
  const [direction, setDirection] = useState(1)
  const mountedRef = useRef(true)
  const activeContextRef = useRef<{ jobId: string | null; chapterNumber: number; version?: string; updatedAt?: string }>({
    jobId: null,
    chapterNumber: 1,
    version: undefined,
    updatedAt: undefined,
  })
  const downstreamSeqRef = useRef(0)
  const editSeqRef = useRef(0)
  const draftRevRef = useRef(0)
  const editSessionRef = useRef<{
    id: number
    jobId: string
    chapterNumber: number
    version?: string
    updatedAt?: string
    title: string
    content: string
  } | null>(null)

  useEffect(() => { localStorage.setItem(FONT_KEY, fontSize) }, [fontSize])

  const sorted = useMemo(() => [...chapters].sort((a, b) => a.chapterNumber - b.chapterNumber), [chapters])
  useEffect(() => {
    if (sorted.length > 0 && !sorted.some((c) => c.chapterNumber === selectedNum)) setSelectedNum(sorted[0].chapterNumber)
  }, [sorted, selectedNum])
  const active = sorted.find((c) => c.chapterNumber === selectedNum) ?? null
  const position = sorted.findIndex((c) => c.chapterNumber === selectedNum)
  activeContextRef.current = {
    jobId: job?.id ?? null,
    chapterNumber: selectedNum,
    version: active?.version,
    updatedAt: active?.updatedAt,
  }

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      downstreamSeqRef.current += 1
    }
  }, [])

  useEffect(() => {
    editSessionRef.current = null
    downstreamSeqRef.current += 1
    setEditing(false)
    setSaving(false)
    setRecheckingDownstream(false)
    setError(null)
    setConflictDetected(false)
    setConflictLatest(null)
    setSyncingConflict(false)
  }, [job?.id, selectedNum])
  useEffect(() => { setFocus(false) }, [job?.id])

  const downstreamKey = job && active ? downstreamSlotKey(job.id, active.chapterNumber, active.version ?? '') : ''
  const rawDownstreamPanel = downstreamKey ? downstreamByKey.get(downstreamKey) ?? null : null
  const downstreamPanel = rawDownstreamPanel
    && job
    && active
    && rawDownstreamPanel.jobId === job.id
    && rawDownstreamPanel.chapterNumber === active.chapterNumber
    && (!active.version || rawDownstreamPanel.chapterVersion === active.version)
    ? rawDownstreamPanel
    : null

  const setDownstreamPanelFor = (panel: DownstreamPanelState | null, key = downstreamKey) => {
    if (!key) return
    setDownstreamByKey((old) => {
      const next = new Map(old)
      if (!panel) next.delete(key)
      else next.set(key, panel)
      return next
    })
  }

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return q ? sorted.filter((c) => `第${c.chapterNumber}章 ${c.title ?? ''}`.toLowerCase().includes(q)) : sorted
  }, [query, sorted])

  const select = (n: number) => {
    setDirection(n > selectedNum ? 1 : -1)
    setSelectedNum(n)
    if (!focus) document.getElementById('reader-chapter')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }
  const prev = position > 0 ? sorted[position - 1] : null
  const next = position >= 0 && position < sorted.length - 1 ? sorted[position + 1] : null

  // ← / → to turn pages (ignore form inputs, contentEditable, and browser modifier shortcuts)
  useEffect(() => {
    if (editing) return
    const onKey = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey) return
      const target = e.target as HTMLElement | null
      if (target && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))) return
      if (e.key === 'ArrowLeft' && prev) {
        e.preventDefault()
        setDirection(-1)
        setSelectedNum(prev.chapterNumber)
        if (!focus) document.getElementById('reader-chapter')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
      } else if (e.key === 'ArrowRight' && next) {
        e.preventDefault()
        setDirection(1)
        setSelectedNum(next.chapterNumber)
        if (!focus) document.getElementById('reader-chapter')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [editing, focus, prev, next])

  const startEditing = () => {
    if (!job || !active) return
    editSessionRef.current = {
      id: ++editSeqRef.current,
      jobId: job.id,
      chapterNumber: active.chapterNumber,
      version: active.version,
      updatedAt: active.updatedAt,
      title: active.title ?? '',
      content: active.content ?? '',
    }
    draftRevRef.current = 0
    setDraftTitle(active.title ?? '')
    setDraftContent(active.content ?? '')
    setError(null)
    setConflictDetected(false)
    setConflictLatest(null)
    setSyncingConflict(false)
    setEditing(true)
  }

  const cancelEditing = () => {
    editSessionRef.current = null
    setEditing(false)
    setSaving(false)
    setError(null)
    setConflictDetected(false)
    setConflictLatest(null)
    setSyncingConflict(false)
  }

  const syncLatestForConflict = async () => {
    if (!job || !active || syncingConflict) return
    const session = editSessionRef.current
    if (!session || session.jobId !== job.id || session.chapterNumber !== active.chapterNumber) return
    const sessionId = session.id
    const targetJobId = session.jobId
    const targetChapter = session.chapterNumber
    setSyncingConflict(true)
    try {
      const detail = await api.getJob(targetJobId)
      if (editSessionRef.current?.id !== sessionId) return
      const latest = (detail.chapters ?? []).find((c) => c.chapterNumber === targetChapter) ?? null
      if (latest) {
        replaceChapter(targetJobId, latest)
        setConflictLatest(latest)
      } else {
        await loadJobDetails(targetJobId, { afterEvent: true })
      }
    } catch (err) {
      if (editSessionRef.current?.id === sessionId) {
        setError(messageOf(err, '无法获取最新章节内容，请稍后重试。'))
      }
    } finally {
      if (editSessionRef.current?.id === sessionId || !editSessionRef.current) {
        setSyncingConflict(false)
      }
    }
  }

  const adoptConflictBaseline = (replaceDraft: boolean) => {
    if (!conflictLatest || !editSessionRef.current) return
    editSessionRef.current = {
      ...editSessionRef.current,
      version: conflictLatest.version,
      updatedAt: conflictLatest.updatedAt,
      title: conflictLatest.title ?? '',
      content: conflictLatest.content ?? '',
    }
    if (replaceDraft) {
      draftRevRef.current += 1
      setDraftTitle(conflictLatest.title ?? '')
      setDraftContent(conflictLatest.content ?? '')
    }
    setConflictDetected(false)
    setConflictLatest(null)
    setError(null)
    toast(replaceDraft ? '已载入最新已保存版本' : '已切换为最新基线，现在可以保存你的草稿', 'success')
  }

  const save = async () => {
    if (!job || !active || saving) return
    const session = editSessionRef.current
    if (!session || session.jobId !== job.id || session.chapterNumber !== active.chapterNumber) return
    const sessionId = session.id
    const targetJobId = session.jobId
    const targetChapter = session.chapterNumber
    const savedDraftRev = draftRevRef.current
    setSaving(true)
    setError(null)
    setConflictDetected(false)
    try {
      const res = await api.updateChapter(targetJobId, targetChapter, {
        title: draftTitle.trim() || active.title,
        content: draftContent,
        ...(reverify ? { reverify: true } : {}),
        ...(recheckDownstream ? { recheckDownstream: true } : {}),
        ...(session.version
          ? { expectedVersion: session.version }
          : {
              ...(session.updatedAt !== undefined ? { expectedUpdatedAt: session.updatedAt } : {}),
              expectedTitle: session.title,
              expectedContent: session.content,
            }),
      })
      replaceChapter(targetJobId, res.chapter)
      if (!mountedRef.current) return
      const cur = activeContextRef.current
      const savedVersion = res.chapter.version ?? res.downstreamCheck?.chapterVersion ?? ''
      const supersededByNewer = Boolean(
        cur.jobId === targetJobId
        && cur.chapterNumber === targetChapter
        && cur.version
        && savedVersion
        && cur.version !== savedVersion
        && cur.updatedAt
        && res.chapter.updatedAt
        && cur.updatedAt > res.chapter.updatedAt,
      )
      const key = downstreamSlotKey(targetJobId, targetChapter, savedVersion)
      const parsedCheck = parseServerDownstreamCheck(res.downstreamCheck)
      const effectiveCheck: DownstreamCheckState | null = parsedCheck
        ? parsedCheck
        : res.downstreamAudit
          ? { status: 'succeeded', chapterVersion: savedVersion, error: null }
          : null
      if (!supersededByNewer) {
        if (effectiveCheck && effectiveCheck.status !== 'not_requested') {
          setDownstreamPanelFor({
            jobId: targetJobId,
            chapterNumber: targetChapter,
            chapterVersion: effectiveCheck.chapterVersion || savedVersion,
            source: 'save',
            check: effectiveCheck,
            audit: effectiveCheck.status === 'succeeded' ? (res.downstreamAudit ?? null) : null,
          }, key)
        } else {
          setDownstreamPanelFor(null, key)
        }
      }
      if (editSessionRef.current?.id === sessionId) {
        setConflictLatest(null)
        const editedDuringSave = draftRevRef.current !== savedDraftRev
        if (editedDuringSave) {
          editSessionRef.current = {
            ...editSessionRef.current,
            version: res.chapter.version,
            updatedAt: res.chapter.updatedAt,
            title: res.chapter.title ?? '',
            content: res.chapter.content ?? '',
          }
        } else {
          editSessionRef.current = null
          setEditing(false)
        }
        if (supersededByNewer) {
          toast('章节在检查期间已被更新的版本替换，已为你保留最新正文', 'info')
        } else if (effectiveCheck?.status === 'failed') {
          toast(
            editedDuringSave
              ? '先前版本正文已保存（新输入已保留），但后续章节一致性检查未完成'
              : '章节正文已保存，但后续章节一致性检查未完成',
            'info',
          )
        } else if (effectiveCheck?.status === 'succeeded' && (res.downstreamAudit?.affectedChapters?.length ?? 0) > 0) {
          const affectedCount = res.downstreamAudit?.affectedChapters?.length ?? 0
          toast(
            editedDuringSave
              ? `先前版本已保存（新输入已保留），后续检查发现 ${affectedCount} 章可能受影响`
              : `章节已保存，后续检查发现 ${affectedCount} 章可能受影响`,
            'info',
          )
        } else {
          toast(editedDuringSave ? '先前版本已保存，编辑框中刚输入的新修改已为你保留' : '章节已保存', 'success')
        }
      }
    } catch (err) {
      if (editSessionRef.current?.id === sessionId) {
        const isConflict = err instanceof ApiError && (err.status === 409 && err.code !== 'FACTS_STALE')
        const staleChapters = err instanceof ApiError && err.code === 'FACTS_STALE' ? extractStaleChapters(err.data) : []
        setConflictDetected(isConflict)
        if (staleChapters.length > 0) {
          setError(`前序第 ${staleChapters.join('、')} 章事实尚未核验，请先复核这些章节后再保存并复核本章。`)
        } else {
          setError(messageOf(err, isConflict ? '该章节已被其他页面或任务更新，请先核对最新正文后再决定是否以新版为基线保存，你的草稿已保留。' : '保存失败'))
        }
      }
    } finally {
      if (editSessionRef.current?.id === sessionId || !editSessionRef.current) {
        setSaving(false)
      }
    }
  }

  const retryDownstreamCheck = async () => {
    if (!job || !active || recheckingDownstream) return
    const targetJobId = job.id
    const targetChapter = active.chapterNumber
    const targetVersion = active.version ?? downstreamPanel?.chapterVersion ?? ''
    if (!targetVersion) {
      await loadJobDetails(targetJobId, { afterEvent: true })
      toast('已刷新章节版本信息，请再试一次', 'info')
      return
    }
    const seq = ++downstreamSeqRef.current
    setRecheckingDownstream(true)
    try {
      const res = await api.recheckChapterDownstream(targetJobId, targetChapter, targetVersion)
      if (!mountedRef.current || downstreamSeqRef.current !== seq) return
      const cur = activeContextRef.current
      if (cur.jobId !== targetJobId || cur.chapterNumber !== targetChapter) return
      const responseVersion = res.downstreamCheck.chapterVersion || targetVersion
      if (cur.version && cur.version !== responseVersion) return
      const key = downstreamSlotKey(targetJobId, targetChapter, responseVersion)
      setDownstreamPanelFor({
        jobId: targetJobId,
        chapterNumber: targetChapter,
        chapterVersion: responseVersion,
        source: 'recheck',
        check: res.downstreamCheck,
        audit: res.downstreamAudit ?? null,
      }, key)
      const affectedCount = res.downstreamAudit?.affectedChapters?.length ?? 0
      toast(
        affectedCount > 0
          ? `后续一致性检查完成，发现 ${affectedCount} 章可能受影响`
          : '后续章节一致性检查已完成',
        affectedCount > 0 ? 'info' : 'success',
      )
    } catch (err) {
      if (!mountedRef.current || downstreamSeqRef.current !== seq) return
      const cur = activeContextRef.current
      if (cur.jobId !== targetJobId || cur.chapterNumber !== targetChapter) return
      if (cur.version && cur.version !== targetVersion) return
      const apiErr = err instanceof ApiError ? err : null
      const serverCheck = parseServerDownstreamCheck(apiErr?.data?.downstreamCheck)
      const serverErr = serverCheck?.status === 'failed' ? serverCheck.error : null
      const staleChapters = serverErr?.staleChapters ?? extractStaleChapters(apiErr?.data)
      const code = serverErr?.code || apiErr?.code || 'DOWNSTREAM_CHECK_FAILED'
      const retryable = serverErr?.retryable ?? (code !== 'CHAPTER_CONFLICT')
      const boundVersion = serverCheck?.chapterVersion || targetVersion
      if (cur.version && boundVersion !== cur.version) return
      const message = serverErr?.message
        || (code === 'CHAPTER_CONFLICT'
          ? '当前章节正文已在其他位置更新，请先刷新最新正文后再检查。'
          : code === 'DOWNSTREAM_CONTEXT_CHANGED'
            ? '检查期间后续章节或事实已变更，请先刷新最新内容后再重新检查。'
            : code === 'FACTS_STALE' && staleChapters.length > 0
              ? `第 ${staleChapters.join('、')} 章事实尚未核验，请先完成核验后再运行后续一致性检查。`
              : messageOf(err, '后续章节一致性检查失败，请稍后重试'))
      const key = downstreamSlotKey(targetJobId, targetChapter, boundVersion)
      setDownstreamPanelFor({
        jobId: targetJobId,
        chapterNumber: targetChapter,
        chapterVersion: boundVersion,
        source: 'recheck',
        check: {
          status: 'failed',
          chapterVersion: serverCheck ? serverCheck.chapterVersion : targetVersion,
          error: {
            code,
            message,
            retryable,
            ...(staleChapters.length > 0 ? { staleChapters } : {}),
          },
        },
        audit: null,
      }, key)
    } finally {
      if (mountedRef.current && downstreamSeqRef.current === seq) {
        setRecheckingDownstream(false)
      }
    }
  }

  if (!job) {
    return (
      <>
        <PageHeader title="成稿与导出" description="阅读、修订和导出作品。" />
        <EmptyState icon={<BookOpen />} title="还没有选中作品" description="在「实时进度」中选择一部作品后，即可在这里阅读和导出。" action={<Button variant="primary" onClick={() => navigate('monitor')}>选择作品</Button>} />
      </>
    )
  }

  const title = job.title || job.bookPlan?.title || '未命名作品'
  const volumes = Array.isArray(job.bookPlan?.volumes) ? job.bookPlan.volumes : []

  return (
    <>
      <PageHeader
        eyebrow={job.genre}
        title={`《${title}》`}
        description={`已生成 ${sorted.length} / ${job.totalChapters} 章 · 共 ${formatNumber(job.totalWords)} 字`}
        actions={<ExportMenu jobId={job.id} bookTitle={title} completedChapters={sorted.length} totalChapters={job.totalChapters} />}
      />

      <div className="grid items-start gap-6 @[920px]/main:grid-cols-[300px_minmax(0,1fr)]">
        {/* TOC */}
        <Card padding="none" as="aside" className="@[920px]/main:sticky @[920px]/main:top-20">
          <div className="border-b border-line p-4">
            <Input leading={<Search />} type="search" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="章号或标题" aria-label="搜索章节" className="rounded-full" />
          </div>
          {volumes.length > 0 && <Volumes volumes={volumes} />}
          <nav aria-label="章节目录" className="max-h-[300px] overflow-y-auto p-2 @[920px]/main:max-h-[calc(100vh-280px)]">
            {filtered.map((c) => {
              const sel = c.chapterNumber === selectedNum
              return (
                <button
                  key={c.chapterNumber}
                  type="button"
                  onClick={() => select(c.chapterNumber)}
                  aria-current={sel ? 'true' : undefined}
                  className={cn(
                    'relative flex w-full items-center gap-3 rounded-md px-3 py-2.5 text-left transition-[color,background-color,transform] duration-150 active:scale-[.985]',
                    sel ? 'text-primary' : 'text-body hover:bg-surface-2',
                  )}
                >
                  {sel && <motion.span layoutId="toc-active" className="absolute inset-0 rounded-md bg-primary-soft" transition={SPRING_INDICATOR} />}
                  <span className="relative min-w-0 flex-1">
                    <span className={cn('block truncate text-body', sel && 'font-medium')}>{chapterHeading(c)}</span>
                    <span className="block text-caption text-muted">
                      {formatNumber(c.wordCount ?? c.content?.length ?? 0)} 字{c.repairCount ? ` · 修复 ${c.repairCount} 次` : ''}
                    </span>
                  </span>
                  {c.verified !== false && <CheckCircle2 className="relative size-4 shrink-0 text-success" aria-label="已审校" />}
                </button>
              )
            })}
            {filtered.length === 0 && <p className="py-10 text-center text-caption text-muted">{sorted.length ? '没有符合条件的章节' : '暂无已生成的章节'}</p>}
          </nav>
        </Card>

        {/* Reader */}
        <Card as="article" padding="none" id="reader-chapter" className="scroll-mt-20 overflow-hidden">
          {active ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-5 py-3 sm:px-8">
                <div className="flex items-center gap-2 text-caption text-muted">
                  <span className="tabular-nums">{position + 1} / {sorted.length}</span>
                  {active.verified !== false && <Badge tone="success" icon={<CheckCircle2 />}>已审校</Badge>}
                </div>
                <div className="flex items-center gap-1">
                  {!editing && (
                    <>
                      <Segmented
                        size="sm"
                        value={fontSize}
                        onChange={setFontSize}
                        ariaLabel="正文字号"
                        options={[
                          { value: 'sm', label: <Type className="size-3" /> },
                          { value: 'md', label: <Type className="size-3.5" /> },
                          { value: 'lg', label: <Type className="size-4" /> },
                        ]}
                      />
                      <IconButton label="专注阅读" size="sm" onClick={() => setFocus(true)}><Maximize2 className="size-4" /></IconButton>
                      <Button size="sm" variant="ghost" icon={<Edit3 className="size-4" />} onClick={startEditing}>编辑</Button>
                    </>
                  )}
                  {editing && (
                    <>
                      <Button size="sm" variant="ghost" icon={<X className="size-4" />} onClick={cancelEditing}>取消</Button>
                      <Button size="sm" variant="primary" loading={saving} icon={<Save className="size-4" />} onClick={() => void save()}>保存</Button>
                    </>
                  )}
                </div>
              </div>

              <div className="px-5 py-8 sm:px-10 md:py-12">
                <AnimatePresence initial={false}>
                  {error && (
                    <motion.div {...COLLAPSE_MOTION} className="overflow-hidden">
                      <Alert
                        tone="danger"
                        className="mb-6"
                        onClose={() => { setError(null); setConflictDetected(false) }}
                        action={conflictDetected && job ? (
                          <Button size="sm" variant="secondary" loading={syncingConflict} onClick={() => void syncLatestForConflict()}>
                            查看最新正文
                          </Button>
                        ) : undefined}
                      >
                        {error}
                      </Alert>
                    </motion.div>
                  )}
                  {editing && conflictLatest && (
                    <motion.div {...COLLAPSE_MOTION} className="overflow-hidden">
                      <div className="mb-6 rounded-xl border border-warning/35 bg-warning-soft/50 p-4">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div>
                            <p className="text-body font-medium text-ink">最新已保存版本：{chapterHeading(conflictLatest)}</p>
                            <p className="text-caption text-muted">
                              共 {formatNumber(conflictLatest.wordCount ?? conflictLatest.content?.length ?? 0)} 字 · 请核对下方最新正文并按需合并到你的草稿
                            </p>
                          </div>
                          <div className="flex flex-wrap items-center gap-2">
                            <Button size="sm" variant="primary" onClick={() => adoptConflictBaseline(false)}>
                              已核对，以新版为基线继续保存
                            </Button>
                            <Button size="sm" variant="ghost" onClick={() => adoptConflictBaseline(true)}>
                              放弃草稿并载入新版
                            </Button>
                          </div>
                        </div>
                        <pre className="mt-3 max-h-56 overflow-y-auto whitespace-pre-wrap break-words rounded-lg border border-line bg-surface p-3 font-serif text-caption leading-relaxed text-body">
                          {conflictLatest.content}
                        </pre>
                      </div>
                    </motion.div>
                  )}
                  {downstreamPanel && (
                    <motion.div {...COLLAPSE_MOTION} className="overflow-hidden">
                      <DownstreamAuditCard
                        panel={downstreamPanel}
                        rechecking={recheckingDownstream}
                        onRetry={() => void retryDownstreamCheck()}
                        onRefreshLatest={() => { if (job) void loadJobDetails(job.id, { afterEvent: true }) }}
                        onJumpChapter={select}
                        onClose={() => setDownstreamPanelFor(null)}
                      />
                    </motion.div>
                  )}
                </AnimatePresence>
                <AnimatePresence mode="wait" initial={false}>
                  {editing ? (
                    <motion.div key="editor-mode" {...TAB_MOTION} className="mx-auto grid max-w-[46rem] gap-4">
                      <input
                        value={draftTitle}
                        onChange={(e) => { draftRevRef.current += 1; setDraftTitle(e.target.value) }}
                        placeholder="章节标题"
                        className="w-full border-0 border-b border-line bg-transparent pb-2 font-display text-headline text-ink transition-colors focus:border-primary focus:outline-none"
                      />
                      <textarea
                        rows={24}
                        value={draftContent}
                        onChange={(e) => { draftRevRef.current += 1; setDraftContent(e.target.value) }}
                        className={cn('w-full resize-y rounded-md bg-surface-2 p-5 font-serif text-ink transition-shadow focus:outline-none focus:ring-2 focus:ring-primary/30', FONT[fontSize])}
                      />
                      <div className="flex flex-wrap items-center justify-between gap-4">
                        <div className="flex flex-wrap gap-5">
                          <Checkbox checked={reverify} onChange={setReverify} label="保存后重新审校" />
                          <Checkbox checked={recheckDownstream} onChange={setRecheckDownstream} label="检查后续章节一致性" />
                        </div>
                        <span className="text-caption tabular-nums text-muted">{draftContent.length.toLocaleString()} 字</span>
                      </div>
                    </motion.div>
                  ) : (
                    <motion.div key="read-mode" {...TAB_MOTION}>
                      <AnimatePresence mode="wait" initial={false} custom={direction}>
                        <motion.div
                          key={active.chapterNumber}
                          custom={direction}
                          initial={{ opacity: 0, x: direction * 18 }}
                          animate={{ opacity: 1, x: 0, transition: { duration: 0.22, ease: EASE_OUT } }}
                          exit={{ opacity: 0, x: direction * -18, transition: { duration: 0.12, ease: EASE_EXIT } }}
                          className="mx-auto max-w-[42rem]"
                        >
                          <h2 className="mb-8 text-center font-serif text-headline font-normal text-ink">{chapterHeading(active)}</h2>
                          <Prose content={active.content} size={fontSize} />
                        </motion.div>
                      </AnimatePresence>
                    </motion.div>
                  )}
                </AnimatePresence>
              </div>

              {!editing && <PageTurner prev={prev} next={next} onSelect={select} />}
            </>
          ) : (
            <EmptyState className="m-6 border-0" icon={<FileText />} title="选择一章开始阅读" />
          )}
        </Card>
      </div>

      <FocusReader
        open={focus && !!active}
        onClose={() => setFocus(false)}
        chapter={active}
        chapters={sorted}
        size={fontSize}
        onSizeChange={setFontSize}
        bookTitle={title}
        direction={direction}
        prev={prev}
        next={next}
        onSelect={select}
      />
    </>
  )
}

function DownstreamAuditCard({
  panel,
  rechecking,
  onRetry,
  onRefreshLatest,
  onJumpChapter,
  onClose,
}: {
  panel: DownstreamPanelState
  rechecking: boolean
  onRetry: () => void
  onRefreshLatest: () => void
  onJumpChapter: (chapterNumber: number) => void
  onClose: () => void
}) {
  const { check, audit, source } = panel
  if (check.status === 'failed') {
    const err = check.error
    const code = err.code || 'DOWNSTREAM_CHECK_FAILED'
    const isSourceConflict = code === 'CHAPTER_CONFLICT'
    const isVersionConflict = isSourceConflict || code === 'DOWNSTREAM_CONTEXT_CHANGED'
    const staleChapters = err.staleChapters ?? []
    const canRetry = Boolean(!isSourceConflict && err.retryable !== false)
    return (
      <div className="mb-6 rounded-xl border border-warning/35 bg-warning-soft/50 p-4" role="status">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex min-w-0 flex-1 items-start gap-2.5">
            <AlertTriangle className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden />
            <div className="min-w-0 flex-1">
              <p className="text-body font-medium text-ink">
                {source === 'save' ? '章节正文已保存，但后续章节一致性检查未完成' : '后续章节一致性检查未完成（章节正文保持已保存状态）'}
              </p>
              <p className="mt-1 text-caption text-body">{err?.message || '检查过程出现异常，你可以直接重试检查，无需重复保存正文。'}</p>
              {staleChapters.length > 0 && (
                <div className="mt-2 flex flex-wrap items-center gap-1.5 text-caption text-muted">
                  <span>需先核验章节：</span>
                  {staleChapters.map((n) => (
                    <button
                      key={n}
                      type="button"
                      onClick={() => onJumpChapter(n)}
                      className="rounded-md border border-line bg-surface px-2 py-0.5 font-medium text-primary transition-colors hover:bg-surface-2"
                    >
                      第 {n} 章
                    </button>
                  ))}
                </div>
              )}
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {canRetry && (
              <Button size="sm" variant="primary" loading={rechecking} icon={<RefreshCw className="size-3.5" />} onClick={onRetry}>
                重试后续一致性检查
              </Button>
            )}
            {isVersionConflict && (
              <Button size="sm" variant="secondary" icon={<RefreshCw className="size-3.5" />} onClick={onRefreshLatest}>
                刷新最新正文
              </Button>
            )}
            <IconButton label="关闭提示" size="sm" onClick={onClose}><X className="size-3.5" /></IconButton>
          </div>
        </div>
      </div>
    )
  }

  const checkedCount = audit?.checkedCount ?? 0
  const affected = Array.isArray(audit?.affectedChapters) ? audit.affectedChapters : []
  if (affected.length === 0) {
    return (
      <Alert tone="success" className="mb-6" onClose={onClose}>
        {checkedCount > 0
          ? `后续章节一致性检查通过：已核验后续 ${checkedCount} 章，未发现冲突。`
          : '章节已保存：本章之后暂无后续章节需要检查。'}
      </Alert>
    )
  }

  return (
    <div className="mb-6 rounded-xl border border-warning/35 bg-warning-soft/40 p-4" role="status">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex items-start gap-2.5">
          <AlertTriangle className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden />
          <div>
            <p className="text-body font-medium text-ink">
              后续章节一致性检查完成：已核验 {checkedCount} 章，发现 {affected.length} 章可能受影响
            </p>
            <p className="mt-0.5 text-caption text-muted">本章正文已保存；以下后续章节可能与新修改存在设定或剧情出入，建议按需核对。</p>
          </div>
        </div>
        <IconButton label="关闭结果" size="sm" onClick={onClose}><X className="size-3.5" /></IconButton>
      </div>
      <div className="mt-3 grid gap-2.5">
        {affected.map((item) => (
          <div key={item.chapterNumber} className="rounded-lg border border-line bg-surface p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Badge tone="warning">第 {item.chapterNumber} 章</Badge>
                {item.summary && <span className="text-caption font-medium text-ink">{item.summary}</span>}
              </div>
              <Button size="sm" variant="ghost" iconRight={<ArrowRight className="size-3.5" />} onClick={() => onJumpChapter(item.chapterNumber)}>
                前往第 {item.chapterNumber} 章
              </Button>
            </div>
            {Array.isArray(item.issues) && item.issues.length > 0 && (
              <ul className="mt-2 grid gap-1.5 text-caption text-body">
                {item.issues.map((rawIssue, idx) => {
                  const formatted = formatDownstreamIssue(rawIssue)
                  return (
                    <li key={idx} className="rounded-md bg-surface-2/70 px-2.5 py-1.5">
                      <p className="font-medium text-ink">{formatted.title}</p>
                      {formatted.quote && <p className="mt-0.5 text-muted">原文：「{formatted.quote}」</p>}
                      {formatted.suggestion && <p className="mt-0.5 text-muted">建议：{formatted.suggestion}</p>}
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        ))}
      </div>
    </div>
  )
}

function Prose({ content, size }: { content: string; size: FontSize }) {
  const paragraphs = useMemo(() => content.split(/\n+/).map((p) => p.trim()).filter(Boolean), [content])
  return (
    <div className={cn('font-serif tracking-[.02em] text-ink', FONT[size])}>
      {paragraphs.map((p, i) => <p key={i} className="mb-[1em] indent-[2em]">{p}</p>)}
    </div>
  )
}

function PageTurner({ prev, next, onSelect }: { prev: ChapterRecord | null; next: ChapterRecord | null; onSelect: (n: number) => void }) {
  return (
    <nav aria-label="章节翻页" className="grid grid-cols-2 border-t border-line">
      <button type="button" disabled={!prev} onClick={() => prev && onSelect(prev.chapterNumber)} className="group flex items-center gap-3 px-6 py-4 text-left transition-[background-color,transform] duration-150 hover:bg-surface-2 active:scale-[.99] disabled:pointer-events-none disabled:opacity-40">
        <ArrowLeft className="size-4 text-muted transition-transform duration-200 ease-[var(--ease-emphasized)] group-hover:-translate-x-1" />
        <span className="min-w-0"><span className="block text-caption text-muted">上一章</span><span className="block truncate text-body text-ink">{prev ? chapterHeading(prev) : '没有了'}</span></span>
      </button>
      <button type="button" disabled={!next} onClick={() => next && onSelect(next.chapterNumber)} className="group flex items-center justify-end gap-3 border-l border-line px-6 py-4 text-right transition-[background-color,transform] duration-150 hover:bg-surface-2 active:scale-[.99] disabled:pointer-events-none disabled:opacity-40">
        <span className="min-w-0"><span className="block text-caption text-muted">下一章</span><span className="block truncate text-body text-ink">{next ? chapterHeading(next) : '没有了'}</span></span>
        <ArrowRight className="size-4 text-muted transition-transform duration-200 ease-[var(--ease-emphasized)] group-hover:translate-x-1" />
      </button>
    </nav>
  )
}

function Volumes({ volumes }: { volumes: NonNullable<NonNullable<import('../lib/types').JobRecord['bookPlan']>['volumes']> }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="border-b border-line">
      <button type="button" onClick={() => setOpen(!open)} className="flex w-full items-center justify-between px-4 py-3 text-caption font-medium text-body transition-colors duration-150 hover:bg-surface-2">
        分卷 · {volumes.length} 卷
        <ChevronDown className={cn('size-4 transition-transform duration-200 ease-[var(--ease-emphasized)]', open && 'rotate-180')} />
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.ul {...COLLAPSE_MOTION} className="overflow-hidden px-4">
            {volumes.map((v, i) => {
              const volNo = v.volume ?? v.volumeNumber ?? i + 1
              const start = Array.isArray(v.chapters) ? v.chapters[0] : v.startChapter
              const end = Array.isArray(v.chapters) ? v.chapters[1] : v.endChapter
              return (
                <li key={i} className="pb-3 text-caption">
                  <span className="font-medium text-primary">第{volNo}卷 {v.title}</span>
                  {start && end && <span className="ml-1.5 text-muted">第{start}–{end}章</span>}
                  {v.summary && <p className="mt-0.5 line-clamp-2 text-muted">{v.summary}</p>}
                  {v.escalation?.pressure && (
                    <p title={v.escalation.pressure} className="mt-0.5 truncate text-[11px] text-body">压迫：{v.escalation.pressure}</p>
                  )}
                </li>
              )
            })}
          </motion.ul>
        )}
      </AnimatePresence>
    </div>
  )
}

function ExportMenu({ jobId, bookTitle, completedChapters, totalChapters }: { jobId: string; bookTitle: string; completedChapters: number; totalChapters: number }) {
  const toast = useToast()
  const [downloading, setDownloading] = useState<'txt' | 'md' | 'docx' | null>(null)

  const handleExport = async (fmt: 'txt' | 'md' | 'docx', label: string) => {
    if (downloading) return
    setDownloading(fmt)
    try {
      await downloadFile(api.getExportUrl(jobId, fmt), `${bookTitle}.${fmt}`)
      const partial = totalChapters > 0 && completedChapters < totalChapters
        ? `（当前已完成的 ${completedChapters}/${totalChapters} 章）`
        : ''
      toast(`已导出 ${label}${partial}`, 'success')
    } catch (err) {
      toast(messageOf(err, `导出 ${label} 失败，请稍后重试`), 'danger')
    } finally {
      setDownloading(null)
    }
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button
        variant="secondary"
        size="sm"
        loading={downloading === 'txt'}
        disabled={downloading !== null && downloading !== 'txt'}
        icon={<Download className="size-4" />}
        onClick={() => void handleExport('txt', 'TXT 正文')}
      >
        TXT
      </Button>
      <Button
        variant="secondary"
        size="sm"
        loading={downloading === 'md'}
        disabled={downloading !== null && downloading !== 'md'}
        icon={<FileText className="size-4" />}
        onClick={() => void handleExport('md', 'Markdown 文稿')}
      >
        Markdown
      </Button>
      <Button
        variant="gradient"
        size="sm"
        loading={downloading === 'docx'}
        disabled={downloading !== null && downloading !== 'docx'}
        icon={<Download className="size-4" />}
        title="番茄完本批量上传格式：标题1拆章、第1章 标题、无简介分隔线、单文件≤5MB"
        onClick={() => void handleExport('docx', '番茄投稿 DOCX')}
      >
        番茄投稿 DOCX
      </Button>
    </div>
  )
}

function FocusReader({
  open, onClose, chapter, chapters, size, onSizeChange, bookTitle, direction, prev, next, onSelect,
}: {
  open: boolean
  onClose: () => void
  chapter: ChapterRecord | null
  chapters: ChapterRecord[]
  size: FontSize
  onSizeChange: (s: FontSize) => void
  bookTitle: string
  direction: number
  prev: ChapterRecord | null
  next: ChapterRecord | null
  onSelect: (n: number) => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  const { scrollYProgress } = useScroll({ container: ref })
  const progress = useSpring(scrollYProgress, { stiffness: 320, damping: 36, restDelta: 0.001 })

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      window.removeEventListener('keydown', onKey)
      document.body.style.overflow = previousOverflow
    }
  }, [open, onClose])
  useEffect(() => { ref.current?.scrollTo({ top: 0 }) }, [chapter?.chapterNumber])

  return createPortal(
    <AnimatePresence>
      {open && chapter && (
        <motion.div
          role="dialog"
          aria-modal="true"
          aria-label="专注全屏阅读"
          initial={{ opacity: 0, scale: 0.985 }}
          animate={{ opacity: 1, scale: 1, transition: { duration: 0.24, ease: EASE_OUT } }}
          exit={{ opacity: 0, scale: 0.99, transition: { duration: 0.14, ease: EASE_EXIT } }}
          className="fixed inset-0 z-[80] bg-surface"
        >
          <motion.div className="nf-gradient-bg absolute inset-x-0 top-0 z-10 h-0.5 origin-left" style={{ scaleX: progress }} />
          <div className="absolute inset-x-0 top-0 z-10 flex flex-wrap items-center justify-between gap-3 border-b border-line/70 bg-surface/85 px-4 py-2.5 backdrop-blur sm:px-6">
            <div className="flex min-w-0 items-center gap-2">
              <span className="truncate text-body font-medium text-ink">《{bookTitle}》</span>
              <span className="hidden text-caption text-muted md:inline">· {chapterHeading(chapter)}</span>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Select
                aria-label="快速选章"
                value={chapter.chapterNumber}
                onChange={(e) => onSelect(Number(e.target.value))}
                className="h-8 max-w-[200px] rounded-full text-caption"
              >
                {chapters.map((c) => (
                  <option key={c.chapterNumber} value={c.chapterNumber}>{chapterHeading(c)}</option>
                ))}
              </Select>
              <Segmented
                size="sm"
                value={size}
                onChange={onSizeChange}
                ariaLabel="正文字号"
                options={[
                  { value: 'sm', label: 'A-' },
                  { value: 'md', label: 'A' },
                  { value: 'lg', label: 'A+' },
                ]}
              />
              <span className="hidden text-caption text-muted lg:inline">← → 翻章 · Esc 退出</span>
              <Button size="sm" variant="ghost" icon={<Minimize2 className="size-4" />} onClick={onClose}>退出</Button>
            </div>
          </div>
          <div ref={ref} className="h-full overflow-y-auto px-6 pb-24 pt-24">
            <AnimatePresence mode="wait" initial={false} custom={direction}>
              <motion.div
                key={chapter.chapterNumber}
                custom={direction}
                initial={{ opacity: 0, x: direction * 18 }}
                animate={{ opacity: 1, x: 0, transition: { duration: 0.22, ease: EASE_OUT } }}
                exit={{ opacity: 0, x: direction * -18, transition: { duration: 0.12, ease: EASE_EXIT } }}
                className="mx-auto max-w-[42rem]"
              >
                <h2 className="mb-10 text-center font-serif text-[26px] font-normal text-ink">{chapterHeading(chapter)}</h2>
                <Prose content={chapter.content} size={size} />
                <div className="mt-16 flex items-center justify-between gap-4 border-t border-line pt-6">
                  <Button variant="ghost" disabled={!prev} icon={<ArrowLeft className="size-4" />} onClick={() => prev && onSelect(prev.chapterNumber)}>上一章</Button>
                  <span className="text-caption tabular-nums text-muted">{formatNumber(chapter.wordCount ?? chapter.content.length)} 字</span>
                  <Button variant="tonal" disabled={!next} iconRight={<ArrowRight className="size-4" />} onClick={() => next && onSelect(next.chapterNumber)}>下一章</Button>
                </div>
              </motion.div>
            </AnimatePresence>
          </div>
        </motion.div>
      )}
    </AnimatePresence>,
    document.body,
  )
}
