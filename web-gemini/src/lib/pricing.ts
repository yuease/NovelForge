import type { JobRecord, LLMProvider, TokenUsageSummary } from './types'

// 2026-11 spot reference exchange rate (1 USD ≈ 6.67 CNY)
export const USD_TO_CNY = 6.67

export interface ModelRateSpec {
  id: string
  label: string
  inputCnyPer1M: number
  cacheReadCnyPer1M: number
  outputCnyPer1M: number
  currencyBasis: 'USD' | 'CNY'
  rateNote: string
  isApproximate?: boolean
}

function usdRate(
  id: string,
  label: string,
  inputUsd: number,
  outputUsd: number,
  cacheReadUsd: number,
  rateNote: string,
  isApproximate = false,
): ModelRateSpec {
  return {
    id,
    label,
    inputCnyPer1M: inputUsd * USD_TO_CNY,
    cacheReadCnyPer1M: cacheReadUsd * USD_TO_CNY,
    outputCnyPer1M: outputUsd * USD_TO_CNY,
    currencyBasis: 'USD',
    rateNote: `${rateNote} ($${inputUsd}/$${outputUsd}/1M)`,
    isApproximate,
  }
}

/**
 * DeepSeek Beijing peak hours: Mon-Fri 09:00-12:00 & 14:00-18:00 UTC+8.
 */
export function isDeepSeekPeakBeijingTime(now = new Date()): boolean {
  const utcMs = now.getTime() + now.getTimezoneOffset() * 60_000
  const bj = new Date(utcMs + 8 * 3600_000)
  const day = bj.getUTCDay()
  if (day === 0 || day === 6) return false
  const hour = bj.getUTCHours()
  return (hour >= 9 && hour < 12) || (hour >= 14 && hour < 18)
}

export function resolveModelAlias(modelName?: string, provider?: LLMProvider): string {
  const raw = String(modelName || '').trim().toLowerCase()
  if (!raw) {
    if (provider === 'vertex') return 'gemini-3.8-flash'
    if (provider === 'gemini') return 'gemini-2.5-flash'
    if (provider === 'deepseek') return 'deepseek-flash'
    if (provider === 'anthropic') return 'claude-sonnet'
    if (provider === 'openai') return 'gpt-4o'
    if (provider === 'mock') return 'mock'
    return ''
  }
  if (raw === '4a' || /^gemini-4-argon(?:-(?:latest|preview|exp|\d+))?$/.test(raw)) return 'gemini-4-argon'
  if (raw === '4h' || /^gemini-4-hydrogen(?:-(?:latest|preview|exp|\d+))?$/.test(raw)) return 'gemini-4-hydrogen'
  if (raw === '3.8f' || /^gemini-3\.8-flash(?:-(?:latest|preview|exp|\d+))?$/.test(raw)) return 'gemini-3.8-flash'
  if (/^(?:gemini-)?(?:3\.5-)?flash-lite(?:-latest)?$/.test(raw)) return 'gemini-3.5-flash-lite'
  if (/^gemini-3\.5-flash(?:-(?:latest|preview|exp|\d+))?$/.test(raw)) return 'gemini-3.5-flash'
  if (/^gemini-3\.1-pro(?:-preview)?$/.test(raw)) return 'gemini-3.1-pro-preview'
  if (/^gemini-2\.5-pro(?:-(?:latest|preview|exp|\d+))?$/.test(raw)) return 'gemini-2.5-pro'
  if (/^gemini-2\.5-flash(?:-(?:latest|preview|exp|\d+))?$/.test(raw)) return 'gemini-2.5-flash'
  if (raw === 'deepseek-v4-pro' || raw === 'deepseek-reasoner') return 'deepseek-v4-pro'
  if (raw === 'deepseek-flash' || raw === 'deepseek-chat') return 'deepseek-flash'
  if (/^claude-(?:\d+(?:[.-]\d+)?-)?sonnet(?:-\d+(?:[.-]\d+)?)?(?:-\d{8}|-latest)?$/.test(raw)) return 'claude-sonnet'
  if (raw === 'gpt-4o' || /^gpt-4o-\d{4}-\d{2}-\d{2}$/.test(raw)) return 'gpt-4o'
  if (raw === 'mock') return 'mock'
  return raw
}

export function getOfficialModelRate(
  modelName?: string,
  provider?: LLMProvider,
  now = new Date(),
): ModelRateSpec {
  if (provider === 'mock') {
    return {
      id: 'mock',
      label: 'Mock 调试',
      inputCnyPer1M: 0,
      cacheReadCnyPer1M: 0,
      outputCnyPer1M: 0,
      currencyBasis: 'CNY',
      rateNote: 'Mock 本地免费模拟',
    }
  }

  const canonical = resolveModelAlias(modelName, provider)
  const ymd = now.toISOString().slice(0, 10)

  switch (canonical) {
    case 'mock':
      return {
        id: 'mock',
        label: 'Mock 调试',
        inputCnyPer1M: 0,
        cacheReadCnyPer1M: 0,
        outputCnyPer1M: 0,
        currencyBasis: 'CNY',
        rateNote: 'Mock 本地免费模拟',
      }

    case 'gemini-4-argon': {
      // Introductory rate $2/$10 through 2026-11-30; Standard $4/$20 starting 2026-12-01
      const isIntro = ymd <= '2026-11-30'
      return isIntro
        ? usdRate('gemini-4-argon', 'Gemini 4 Argon', 2.0, 10.0, 0.2, '官方首发优惠价')
        : usdRate('gemini-4-argon', 'Gemini 4 Argon', 4.0, 20.0, 0.4, '官方标准价')
    }

    case 'gemini-3.8-flash': {
      // Introductory rate $0.75/$3.75 through 2026-12-31; Standard $1.50/$7.50 starting 2027-01-01
      const isIntro = ymd <= '2026-12-31'
      return isIntro
        ? usdRate('gemini-3.8-flash', 'Gemini 3.8 Flash', 0.75, 3.75, 0.075, '官方优惠价')
        : usdRate('gemini-3.8-flash', 'Gemini 3.8 Flash', 1.5, 7.5, 0.15, '官方标准价')
    }

    case 'gemini-4-hydrogen':
      return usdRate('gemini-4-hydrogen', 'Gemini 4 Hydrogen', 1.5, 7.5, 0.075, 'Vertex Global 官方价')

    case 'gemini-3.1-pro-preview':
      return usdRate('gemini-3.1-pro-preview', 'Gemini 3.1 Pro Preview', 2.0, 12.0, 0.2, '官方 <=200K 档')

    case 'gemini-2.5-pro':
      return usdRate('gemini-2.5-pro', 'Gemini 2.5 Pro', 1.25, 10.0, 0.125, '官方 <=200K 档')

    case 'gemini-2.5-flash':
    case 'gemini-3.5-flash-lite':
      return usdRate(canonical, canonical, 0.3, 2.5, 0.03, '官方 Flash-Lite 价')

    case 'gemini-3.5-flash':
      return usdRate('gemini-3.5-flash', 'Gemini 3.5 Flash', 1.5, 9.0, 0.15, '官方历史参考价')

    case 'deepseek-flash': {
      const peak = isDeepSeekPeakBeijingTime(now)
      return {
        id: 'deepseek-flash',
        label: 'DeepSeek Flash',
        inputCnyPer1M: peak ? 2.0 : 1.0,
        cacheReadCnyPer1M: peak ? 0.04 : 0.02,
        outputCnyPer1M: peak ? 8.0 : 4.0,
        currencyBasis: 'CNY',
        rateNote: peak ? 'DeepSeek 官网高峰价 (¥2/¥8/1M)' : 'DeepSeek 官网空闲半价 (¥1/¥4/1M)',
      }
    }

    case 'deepseek-v4-pro': {
      const peak = isDeepSeekPeakBeijingTime(now)
      return {
        id: 'deepseek-v4-pro',
        label: 'DeepSeek V4 Pro',
        inputCnyPer1M: peak ? 9.0 : 4.5,
        cacheReadCnyPer1M: peak ? 0.3 : 0.15,
        outputCnyPer1M: peak ? 27.0 : 13.5,
        currencyBasis: 'CNY',
        rateNote: peak ? 'DeepSeek 官网高峰价 (¥9/¥27/1M)' : 'DeepSeek 官网空闲半价 (¥4.5/¥13.5/1M)',
      }
    }

    case 'gpt-4o':
      return usdRate('gpt-4o', 'GPT-4o', 2.5, 10.0, 1.25, 'OpenAI 官网价')

    case 'claude-sonnet':
      return usdRate('claude-sonnet', 'Claude Sonnet', 2.0, 10.0, 0.1, 'Anthropic 官网价')

    default: {
      const fallbackId = provider === 'deepseek' ? 'deepseek-flash' : provider === 'anthropic' ? 'claude-sonnet' : 'gemini-3.8-flash'
      const base = getOfficialModelRate(fallbackId, provider, now)
      return {
        ...base,
        id: modelName || base.id,
        label: modelName || base.label,
        rateNote: `参考 ${base.label} 费率估算`,
        isApproximate: true,
      }
    }
  }
}

export function computeUsageCostCny(usage: Partial<TokenUsageSummary> | null | undefined, rate: ModelRateSpec): number {
  if (!usage) return 0
  const promptTotal = Math.max(0, Number(usage.promptTokens) || 0)
  const cacheHits = Math.min(promptTotal, Math.max(0, Number(usage.cacheHitTokens) || 0))
  const uncachedPrompt = Math.max(0, promptTotal - cacheHits)
  const completion = Math.max(0, Number(usage.completionTokens) || 0)

  return (
    (uncachedPrompt * rate.inputCnyPer1M +
      cacheHits * rate.cacheReadCnyPer1M +
      completion * rate.outputCnyPer1M) /
    1_000_000
  )
}

export interface JobCostEstimate {
  spentCny: number
  predictedTotalCny: number
  remainingCny: number
  primaryRate: ModelRateSpec
  auxRate: ModelRateSpec | null
  fastRate?: ModelRateSpec | null
  hasApproximateRate: boolean
  predictionBasis: 'mock' | 'completed' | 'measured_chapters' | 'word_budget'
  basisLabel: string
}

const ONE_TIME_STAGES = new Set(['topic_selection', 'book_plan', 'chapter_outlines', 'full_audit'])
const AUX_STAGES = new Set(['chapter_verify', 'fact_extraction', 'arc_archive', 'volume_archive', 'drift_patch'])
const FAST_STAGES = new Set(['style_patch', 'fact_patch', 'seam_patch', 'outline_patch', 'word_adjust', 'chapter_retitle'])

function stageCostCny(
  stageKey: string,
  st: {
    promptTokens?: number
    completionTokens?: number
    cacheHitTokens?: number
    byModel?: Record<string, Partial<TokenUsageSummary>>
  },
  provider: LLMProvider,
  now: Date,
  primaryRate: ModelRateSpec,
  auxRate: ModelRateSpec | null,
  effectiveFastRate: ModelRateSpec,
  residualRate?: ModelRateSpec | null,
): { cost: number; assumedRole: boolean; hasApproximate: boolean; coveredPrompt: number; coveredCompletion: number; coveredCache: number } {
  const stagePrompt = Math.max(0, Number(st.promptTokens) || 0)
  const stageCompletion = Math.max(0, Number(st.completionTokens) || 0)
  const stageCache = Math.max(0, Number(st.cacheHitTokens) || 0)
  const fallbackRoleRate = FAST_STAGES.has(stageKey)
    ? effectiveFastRate
    : AUX_STAGES.has(stageKey)
      ? (auxRate ?? primaryRate)
      : primaryRate

  if (st.byModel && Object.keys(st.byModel).length > 0) {
    let total = 0
    let hasApproximate = false
    let coveredPrompt = 0
    let coveredCompletion = 0
    let coveredCache = 0
    for (const [mName, bucket] of Object.entries(st.byModel)) {
      const mRate = getOfficialModelRate(mName, provider, now)
      if (mRate.isApproximate) hasApproximate = true
      total += computeUsageCostCny(bucket, mRate)
      coveredPrompt += Math.max(0, Number(bucket.promptTokens) || 0)
      coveredCompletion += Math.max(0, Number(bucket.completionTokens) || 0)
      coveredCache += Math.max(0, Number(bucket.cacheHitTokens) || 0)
    }
    const resPrompt = Math.max(0, stagePrompt - coveredPrompt)
    const resCompletion = Math.max(0, stageCompletion - coveredCompletion)
    const resCache = Math.max(0, stageCache - coveredCache)
    let assumedRole = false
    if (resPrompt > 0 || resCompletion > 0) {
      const rate = residualRate ?? fallbackRoleRate
      if (rate.isApproximate) hasApproximate = true
      total += computeUsageCostCny({ promptTokens: resPrompt, completionTokens: resCompletion, cacheHitTokens: resCache }, rate)
      if (!residualRate) assumedRole = true
    }
    return {
      cost: total,
      assumedRole,
      hasApproximate,
      coveredPrompt: Math.max(stagePrompt, coveredPrompt),
      coveredCompletion: Math.max(stageCompletion, coveredCompletion),
      coveredCache: Math.max(stageCache, coveredCache),
    }
  }
  return {
    cost: computeUsageCostCny(st, fallbackRoleRate),
    assumedRole: true,
    hasApproximate: Boolean(fallbackRoleRate.isApproximate),
    coveredPrompt: stagePrompt,
    coveredCompletion: stageCompletion,
    coveredCache: stageCache,
  }
}

export function estimateJobCostCny(
  job: JobRecord | null | undefined,
  fallbackModel?: string,
  now = new Date(),
): JobCostEstimate {
  const provider = job?.llmConfig?.provider || 'mock'
  const primaryModelName = job?.llmConfig?.model || fallbackModel
  const lightModelName = job?.llmConfig?.lightModel
  const fastModelName = job?.llmConfig?.fastModel
  const primaryAlias = resolveModelAlias(primaryModelName, provider)
  const lightAlias = lightModelName ? resolveModelAlias(lightModelName, provider) : ''
  const fastAlias = fastModelName ? resolveModelAlias(fastModelName, provider) : ''
  const primaryRate = getOfficialModelRate(primaryModelName, provider, now)
  const auxRate =
    lightModelName && lightAlias !== primaryAlias
      ? getOfficialModelRate(lightModelName, provider, now)
      : null
  const fastRate =
    fastModelName && fastAlias !== primaryAlias && fastAlias !== lightAlias
      ? getOfficialModelRate(fastModelName, provider, now)
      : null
  const effectiveFastRate = fastModelName
    ? (fastAlias === primaryAlias
      ? primaryRate
      : fastAlias === lightAlias
        ? (auxRate ?? primaryRate)
        : (fastRate ?? primaryRate))
    : (auxRate ?? primaryRate)

  if (provider === 'mock') {
    return {
      spentCny: 0,
      predictedTotalCny: 0,
      remainingCny: 0,
      primaryRate,
      auxRate: null,
      fastRate: null,
      hasApproximateRate: false,
      predictionBasis: 'mock',
      basisLabel: 'Mock 调试免费',
    }
  }

  // 1. Compute actual spent cost so far (choose most complete per-model coverage, never drop residual tokens)
  let spentCny = 0
  let usedStageFallbackAssumption = false
  let usedHistoricalMixAssumption = false
  let usedApproximateRate = false
  const byModel = job?.tokenUsageByModel
  const byModelKeys = byModel ? Object.keys(byModel) : []
  const hasByModel = byModelKeys.length > 0
  const soleHistoricalRate = byModelKeys.length === 1
    ? getOfficialModelRate(byModelKeys[0], provider, now)
    : null
  const stageEntries = job?.stageStats ? Object.entries(job.stageStats) : []
  const hasStageByModel = stageEntries.some(([, st]) => Boolean(st?.byModel && Object.keys(st.byModel).length > 0))

  const totPrompt = Math.max(0, Number(job?.tokenUsage?.promptTokens) || 0)
  const totCompletion = Math.max(0, Number(job?.tokenUsage?.completionTokens) || 0)
  const totCache = Math.max(0, Number(job?.tokenUsage?.cacheHitTokens) || 0)

  let globalCoveredPrompt = 0
  let globalCoveredCompletion = 0
  let globalCoveredCache = 0
  if (hasByModel && byModel) {
    for (const bucket of Object.values(byModel)) {
      globalCoveredPrompt += Math.max(0, Number(bucket.promptTokens) || 0)
      globalCoveredCompletion += Math.max(0, Number(bucket.completionTokens) || 0)
      globalCoveredCache += Math.max(0, Number(bucket.cacheHitTokens) || 0)
    }
  }
  const globalCoveredTokens = globalCoveredPrompt + globalCoveredCompletion

  let stageByModelTokens = 0
  if (hasStageByModel) {
    for (const [, st] of stageEntries) {
      if (!st?.byModel) continue
      for (const bucket of Object.values(st.byModel)) {
        stageByModelTokens += Math.max(0, Number(bucket.promptTokens) || 0) + Math.max(0, Number(bucket.completionTokens) || 0)
      }
    }
  }

  const preferStagePath = stageEntries.length > 0 && (
    (!hasByModel && (hasStageByModel || auxRate || fastRate))
    || (hasStageByModel && stageByModelTokens > globalCoveredTokens)
  )

  if (hasByModel && byModel && !preferStagePath) {
    for (const [mName, bucket] of Object.entries(byModel)) {
      const mRate = getOfficialModelRate(mName, provider, now)
      if (mRate.isApproximate) usedApproximateRate = true
      spentCny += computeUsageCostCny(bucket, mRate)
    }
    const resPrompt = Math.max(0, totPrompt - globalCoveredPrompt)
    const resCompletion = Math.max(0, totCompletion - globalCoveredCompletion)
    const resCache = Math.max(0, totCache - globalCoveredCache)
    if (resPrompt > 0 || resCompletion > 0) {
      if (primaryRate.isApproximate) usedApproximateRate = true
      spentCny += computeUsageCostCny(
        { promptTokens: resPrompt, completionTokens: resCompletion, cacheHitTokens: resCache },
        primaryRate,
      )
      usedStageFallbackAssumption = true
    }
  } else if (preferStagePath) {
    let coveredPrompt = 0
    let coveredCompletion = 0
    let coveredCache = 0
    for (const [stageKey, st] of stageEntries) {
      const res = stageCostCny(stageKey, st, provider, now, primaryRate, auxRate, effectiveFastRate)
      spentCny += res.cost
      if (res.assumedRole) usedStageFallbackAssumption = true
      if (res.hasApproximate) usedApproximateRate = true
      coveredPrompt += res.coveredPrompt
      coveredCompletion += res.coveredCompletion
      coveredCache += res.coveredCache
    }
    const residualPrompt = Math.max(0, totPrompt - coveredPrompt)
    const residualCompletion = Math.max(0, totCompletion - coveredCompletion)
    const residualCache = Math.max(0, totCache - coveredCache)
    if (residualPrompt > 0 || residualCompletion > 0) {
      if (primaryRate.isApproximate) usedApproximateRate = true
      spentCny += computeUsageCostCny(
        { promptTokens: residualPrompt, completionTokens: residualCompletion, cacheHitTokens: residualCache },
        primaryRate,
      )
      usedStageFallbackAssumption = true
    }
  } else {
    if (primaryRate.isApproximate) usedApproximateRate = true
    spentCny = computeUsageCostCny(job?.tokenUsage, primaryRate)
  }

  if (job?.status === 'completed') {
    const completedBasis = usedStageFallbackAssumption
      ? (usedApproximateRate ? '已完本 · 含残差及参考费率估算' : '已完本 · 缺完整分模型明细，按默认角色估算')
      : usedApproximateRate
        ? '已完本 · 含参考费率估算'
        : '已完本 · 按官网费率实算'
    return {
      spentCny,
      predictedTotalCny: spentCny,
      remainingCny: 0,
      primaryRate,
      auxRate,
      fastRate,
      hasApproximateRate: usedApproximateRate,
      predictionBasis: 'completed',
      basisLabel: completedBasis,
    }
  }

  const totalChapters = Math.max(1, Number(job?.totalChapters) || 1)
  const completedChapters = Math.max(0, Number(job?.completedChapters) || 0)

  // 2. Project remaining cost
  let remainingCny = 0
  let predictionBasis: JobCostEstimate['predictionBasis'] = 'word_budget'
  let basisLabel = '按目标字数与调用密度估算'

  if (completedChapters >= 1 && (job?.tokenUsage?.totalTokens || 0) > 0) {
    // Separate one-time setup + historical full_audit usage from recurring chapter-loop usage
    let oneTimePrompt = 0
    let oneTimeCompletion = 0
    let oneTimeCache = 0
    let oneTimeCostCny = 0
    const totTokens = Math.max(1, Number(job?.tokenUsage?.totalTokens) || totPrompt + totCompletion)

    if (stageEntries.length > 0) {
      for (const [k, st] of stageEntries) {
        if (!ONE_TIME_STAGES.has(k)) continue
        const p = Math.max(0, Number(st.promptTokens) || 0)
        const c = Math.max(0, Number(st.completionTokens) || 0)
        const h = Math.max(0, Number(st.cacheHitTokens) || 0)
        oneTimePrompt += p
        oneTimeCompletion += c
        oneTimeCache += h
        if (st.byModel && Object.keys(st.byModel).length > 0) {
          let coveredP = 0
          let coveredC = 0
          let coveredH = 0
          for (const [mName, bucket] of Object.entries(st.byModel)) {
            const mRate = getOfficialModelRate(mName, provider, now)
            if (mRate.isApproximate) usedApproximateRate = true
            oneTimeCostCny += computeUsageCostCny(bucket, mRate)
            coveredP += Math.max(0, Number(bucket.promptTokens) || 0)
            coveredC += Math.max(0, Number(bucket.completionTokens) || 0)
            coveredH += Math.max(0, Number(bucket.cacheHitTokens) || 0)
          }
          const resP = Math.max(0, p - coveredP)
          const resC = Math.max(0, c - coveredC)
          const resH = Math.max(0, h - coveredH)
          if (resP > 0 || resC > 0) {
            if (soleHistoricalRate && globalCoveredTokens >= totPrompt + totCompletion) {
              if (soleHistoricalRate.isApproximate) usedApproximateRate = true
              oneTimeCostCny += computeUsageCostCny({ promptTokens: resP, completionTokens: resC, cacheHitTokens: resH }, soleHistoricalRate)
            } else if (hasByModel && spentCny > 0) {
              oneTimeCostCny += spentCny * Math.min(1, (resP + resC) / totTokens)
              usedHistoricalMixAssumption = true
            } else {
              if (primaryRate.isApproximate) usedApproximateRate = true
              oneTimeCostCny += computeUsageCostCny({ promptTokens: resP, completionTokens: resC, cacheHitTokens: resH }, primaryRate)
              usedStageFallbackAssumption = true
            }
          }
        } else if (soleHistoricalRate && globalCoveredTokens >= totPrompt + totCompletion) {
          // Single historical model covering all tokens: deduct one-time stages at that exact historical rate
          if (soleHistoricalRate.isApproximate) usedApproximateRate = true
          oneTimeCostCny += computeUsageCostCny({ promptTokens: p, completionTokens: c, cacheHitTokens: h }, soleHistoricalRate)
        } else if (hasByModel && spentCny > 0) {
          // Multi-model or partial history without per-stage byModel: approximate deduction by historical token share
          const stageTokens = Math.max(0, Number(st.totalTokens) || p + c)
          oneTimeCostCny += spentCny * Math.min(1, stageTokens / totTokens)
          usedHistoricalMixAssumption = true
        } else {
          const res = stageCostCny(k, st, provider, now, primaryRate, auxRate, effectiveFastRate)
          oneTimeCostCny += res.cost
          if (res.assumedRole) usedStageFallbackAssumption = true
          if (res.hasApproximate) usedApproximateRate = true
        }
      }
    }

    const chPrompt = Math.max(0, totPrompt - oneTimePrompt)
    const chCompletion = Math.max(0, totCompletion - oneTimeCompletion)
    const chCache = Math.max(0, totCache - oneTimeCache)

    const remainingChapters = Math.max(0, totalChapters - completedChapters)
    const scale = remainingChapters / completedChapters

    const remUsage: TokenUsageSummary = {
      promptTokens: chPrompt * scale,
      completionTokens: chCompletion * scale,
      totalTokens: (chPrompt + chCompletion) * scale,
      cacheHitTokens: chCache * scale,
    }

    const measuredChapterCost = spentCny - oneTimeCostCny
    if (hasByModel && !preferStagePath && measuredChapterCost > 0) {
      // Measured multi-model cost (excluding one-time setup & historical full_audit) reflects actual model ratios
      remainingCny = measuredChapterCost * scale
    } else if (stageEntries.length > 0 && (hasStageByModel || auxRate || fastRate)) {
      let stageChapterCost = 0
      for (const [stageKey, st] of stageEntries) {
        if (ONE_TIME_STAGES.has(stageKey)) continue
        const res = stageCostCny(stageKey, st, provider, now, primaryRate, auxRate, effectiveFastRate)
        stageChapterCost += res.cost
        if (res.assumedRole) usedStageFallbackAssumption = true
        if (res.hasApproximate) usedApproximateRate = true
      }
      if (stageChapterCost > 0) {
        remainingCny = stageChapterCost * scale
      } else if (auxRate) {
        if (primaryRate.isApproximate || auxRate.isApproximate) usedApproximateRate = true
        remainingCny = computeUsageCostCny(remUsage, primaryRate) * 0.45 + computeUsageCostCny(remUsage, auxRate) * 0.55
      } else {
        if (primaryRate.isApproximate) usedApproximateRate = true
        remainingCny = computeUsageCostCny(remUsage, primaryRate)
      }
    } else if (auxRate) {
      // With lightModel enabled: ~45% tokens stay on primary model (chapter prose), ~55% run on lightModel
      if (primaryRate.isApproximate || auxRate.isApproximate) usedApproximateRate = true
      const remPrimaryCost = computeUsageCostCny(remUsage, primaryRate) * 0.45
      const remAuxCost = computeUsageCostCny(remUsage, auxRate) * 0.55
      remainingCny = remPrimaryCost + remAuxCost
    } else {
      if (primaryRate.isApproximate) usedApproximateRate = true
      remainingCny = computeUsageCostCny(remUsage, primaryRate)
    }

    // Reserve ~1 average chapter on primaryModel for final full-book audit if not yet done
    if (!job?.stageStats?.full_audit && remainingChapters > 0) {
      if (primaryRate.isApproximate) usedApproximateRate = true
      remainingCny +=
        computeUsageCostCny(
          {
            promptTokens: chPrompt / completedChapters,
            completionTokens: chCompletion / completedChapters,
            cacheHitTokens: chCache / completedChapters,
          },
          primaryRate,
        ) * 0.5
    }

    predictionBasis = 'measured_chapters'
    const approxSuffix = usedApproximateRate ? ' · 含参考费率' : ''
    basisLabel = usedHistoricalMixAssumption
      ? `按已完 ${completedChapters} 章均耗推算（历史多模型缺阶段明细，按占比估算${approxSuffix}）`
      : usedStageFallbackAssumption
        ? `按已完 ${completedChapters} 章均耗推算（含阶段默认角色估算${approxSuffix}）`
        : `按已完 ${completedChapters} 章均耗推算${approxSuffix}`
  } else {
    const remainingChapters = Math.max(0, totalChapters - completedChapters)
    const targetWords = Math.max(2000, Number(job?.targetWords) || totalChapters * 2000)
    const wordsPerCh = targetWords / totalChapters

    // Per-chapter heuristic: ~22k prompt + ~4.8k output tokens (write + verify + fact extraction)
    const chPrompt = 22_000 * remainingChapters
    const chCompletion = wordsPerCh * 1.5 * 1.75 * remainingChapters

    if (auxRate) {
      if (primaryRate.isApproximate || auxRate.isApproximate) usedApproximateRate = true
      remainingCny =
        computeUsageCostCny({ promptTokens: chPrompt * 0.35, completionTokens: chCompletion * 0.55 }, primaryRate) +
        computeUsageCostCny({ promptTokens: chPrompt * 0.65, completionTokens: chCompletion * 0.45 }, auxRate)
    } else {
      if (primaryRate.isApproximate) usedApproximateRate = true
      remainingCny = computeUsageCostCny({ promptTokens: chPrompt, completionTokens: chCompletion }, primaryRate)
    }
    if (usedApproximateRate) {
      basisLabel = '按目标字数与参考费率估算'
    }
  }

  return {
    spentCny,
    predictedTotalCny: spentCny + remainingCny,
    remainingCny,
    primaryRate,
    auxRate,
    fastRate,
    hasApproximateRate: usedApproximateRate,
    predictionBasis,
    basisLabel,
  }
}

export function formatCny(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '¥0.00'
  if (value < 0.01) return '<¥0.01'
  return `¥${value.toFixed(2)}`
}

