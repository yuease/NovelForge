export type POVType = '第一人称' | '第三人称全知' | '第三人称限知'

export type LLMProvider =
  | 'mock'
  | 'deepseek'
  | 'openai'
  | 'openai-siwc'
  | 'gemini'
  | 'vertex'
  | 'anthropic'
  | 'qwen'
  | 'moonshot'
  | 'zhipu'
  | 'siliconflow'
  | 'openrouter'
  | 'ollama'
  | 'openai-compatible'

export type ThinkingMode = 'disabled' | 'enabled' | 'auto'

export type MemeLevel = 'none' | 'light' | 'rich'

export type MemeSourceMode = 'active_only' | 'include_archive_elements'

export type JobStatus =
  | 'pending'
  | 'running'
  | 'paused'
  | 'completed'
  | 'failed'
  | 'error'
  | 'interrupted'

export type TabKey =
  | 'hotspots'
  | 'generator'
  | 'monitor'
  | 'facts'
  | 'reader'
  | 'evaluation'
  | 'acceptance'

export interface HotspotFeedMeta {
  sourceName?: string
  sourceUrl?: string
  boardDate?: string
  lastSuccessAt?: string | null
  lastAttemptAt?: string | null
  cachedAt?: string | null
  usingCache?: boolean
  lastError?: string | null
  feedVersion?: number
  itemCount?: number
  autoRefreshIntervalMs?: number
}

export interface LiveHotspotItem {
  id: string
  title: string
  author?: string
  genre?: string
  rank?: number
  hotScore?: number | string
  sourceName?: string
  sourceUrl?: string
  boardDate?: string
  fetchedAt?: string
  tags?: string[]
  summary?: string
}

export interface HotspotTrope {
  id: string
  title: string
  platform: string
  genre: string
  heatScore?: number
  recommendedPov?: POVType
  tags?: string[]
  hookFormula?: string
  pacingTemplate?: string
  description?: string
  samplePremise?: string
  goldenThreeChapters?: string[]
  exampleLogline?: string
}

export interface GeneratedConcept {
  title: string
  premise?: string
  logline?: string
  hook?: string
  genre: string
  recommendedPov?: POVType
  goldenThreeChapters?:
    | Array<{
        chapter?: number
        hook?: string
        summary?: string
      }>
    | string[]
  coreConflict?: string
  tags?: string[]
}

export interface PublicProviderConfig {
  provider: string
  hasKey: boolean
  maskedKey: string
  baseUrl?: string
  model?: string
  thinkingMode?: ThinkingMode
}

export interface ProviderCatalogEntry {
  providerId: LLMProvider
  label: string
  description: string
  configured: boolean
  baseUrl: string
  defaultBaseUrl: string
  apiKeyMasked: string
  requiresKey: boolean
  selectedModel: string
  models: string[]
  discoverySupported: boolean
  discoveryBlock?: 'vertex-oauth'
  modelSource: 'discovered' | 'preset' | 'manual'
  authKind?: 'oauth'
  oauthState?: SiwcState
  accountLabel?: string
  profileId?: string
  catalogVersion?: number
  allStages?: boolean
  modelLabels?: Record<string, string>
  proxyUrl?: string
  envProxyUrl?: string
}

export type SiwcState = 'signed_out' | 'connected' | 'permission_required' | 'reauthorize' | 'storage_error' | 'disabled'
export type SiwcStatus = {
  enabled: boolean
  configured: boolean
  state: SiwcState
  accountLabel: string
  profileId: string
  quotaLimited: boolean
}

export interface ModelCatalog {
  activeProvider: LLMProvider
  providers: ProviderCatalogEntry[]
}

export interface ProviderTestResult {
  ok: boolean
  provider: string
  model?: string
  baseUrl?: string
  thinkingMode?: ThinkingMode
  latencyMs?: number
  replyPreview?: string
  usage?: unknown
  error?: string
  code?: string
}

export type BudgetProfile = 'balanced' | 'long_book' | 'custom'

export interface StageBudgets {
  chapter?: number
  arc?: number
  verify?: number
  repair?: number
  audit?: number
}

export type StageThinkingBucket =
  | 'book_plan'
  | 'chapter_outlines'
  | 'chapter_writing'
  | 'chapter_verify'
  | 'fast_patch'
  | 'archive'
  | 'full_audit'

export type StageThinkingLevel = 'auto' | 'off' | 'minimal' | 'low' | 'medium' | 'high'
export type StageThinkingMap = Partial<Record<StageThinkingBucket, StageThinkingLevel>>

export interface LLMConfig {
  provider: LLMProvider
  useSavedConnection?: boolean
  baseUrl?: string
  apiKey?: string
  model?: string
  lightModel?: string
  fastModel?: string
  temperature?: number
  thinkingMode?: ThinkingMode
  thinkingModeSource?: 'user' | 'default' | 'auto' | string
  budgetProfile?: BudgetProfile
  stageBudgets?: StageBudgets
  stageThinking?: StageThinkingMap
  maxRetries?: number
  timeoutMs?: number
  autoResumeOnRateLimit?: boolean
  testScenario?: string
}

export interface CreateJobInput {
  title?: string
  premise: string
  genre: string
  pov: POVType
  targetWords: number
  totalChapters: number
  styleGuide?: string
  memeLevel?: MemeLevel
  memeSourceMode?: MemeSourceMode
  maxRepairRetries?: number
  enableDeAi?: boolean
  enableEvaluation?: boolean
  evalConfig?: {
    mode?: 'full' | 'flash_only' | 'pro_only'
    provider?: LLMProvider
    flashModel?: string
    proModel?: string
  }
  preferFreeform?: boolean
  hotspotContext?: unknown
  llmConfig: LLMConfig
}

export interface StageStat {
  calls?: number
  retries?: number
  durationMs?: number
  promptTokens?: number
  completionTokens?: number
  totalTokens?: number
  cacheHitTokens?: number
  byModel?: Record<string, Partial<TokenUsageSummary>>
}

export type AuditVerdict = 'ready' | 'revise_recommended' | 'blocked'

export interface AuditFinding {
  code?: string
  type?: string
  rule?: string
  source?: string
  chapterNumber?: number
  message?: string
  quote?: string
  fixHint?: string
  penalty?: number
  repairable?: boolean
}

export interface AuditLocalDiagnostics {
  version?: number
  coverage?: {
    chaptersScanned?: number
    totalChapters?: number
    arcsWithSkeleton?: number
    totalArcs?: number
    trackedAccounts?: number
    staleDriftsSkipped?: number
  }
  stats?: Record<string, number>
  hardBlockerCount?: number
  hardBlockers?: AuditFinding[]
  capItems?: AuditFinding[]
  advisories?: AuditFinding[]
}

export interface AuditGateOverride {
  at?: string
  note?: string
  hardBlockerCount?: number
}

export interface AuditReport {
  passed?: boolean
  score?: number
  rawScore?: number
  auditScoreCap?: number
  verdict?: AuditVerdict | string
  summary?: string
  blockingIssues?: AuditFinding[]
  issueChapters?: number[]
  recommendations?: string[]
  auditInputHash?: string
  localDiagnostics?: AuditLocalDiagnostics | null
  unresolvedDrifts?: DriftLedgerEntry[]
  [key: string]: unknown
}

export interface AuditGate {
  chaptersComplete?: boolean
  wordCountInRange?: boolean
  auditPassed?: boolean
  exportValid?: boolean
  allPassed?: boolean
  passed?: boolean
  reasons?: string[]
  verdict?: AuditVerdict | string
  score?: number
  rawScore?: number
  scoreCap?: number
  hardBlockerCount?: number
  localDiagnostics?: AuditLocalDiagnostics | null
  unresolvedDrifts?: DriftLedgerEntry[]
  revisionEntry?: {
    route?: string
    chapters?: number[]
  } | null
  override?: AuditGateOverride | null
}

export interface TopicPackage {
  title?: string
  premise?: string
  coreConflict?: string
  protagonistMotivation?: string
  mainPlot?: string
  goldenThreeChapters?: unknown[]
  candidates?: Array<{
    title?: string
    coreConflict?: string
    genreFit?: number
    novelty?: number
    longFormPotential?: number
  }>
  selectionReason?: string
  inspirationMode?: string
  sourceRefs?: Array<{ title?: string; sourceName?: string; sourceUrl?: string; boardDate?: string }>
  lockedAt?: string
}

export interface JobErrorObject {
  code?: string
  message?: string
  chapterNumber?: number | null
  issues?: Array<{
    type?: string
    severity?: string
    message?: string
    sourceChapter?: number
  }>
  retryable?: boolean
  retryAt?: string | null
  quotaScope?: 'long' | 'short' | 'unknown' | string | null
  quotaKind?: 'billing' | 'usage' | 'rate' | 'unknown' | string | null
  resetSource?: string | null
  resumePolicy?: 'manual' | string | null
  provider?: string | null
  model?: string | null
}

export interface JobLogEntry {
  ts?: string
  level?: string
  stage?: string
  message?: string
  meta?: unknown
}

export interface AutoRetryState {
  waiting?: boolean
  code?: string
  message?: string
  attempt?: number
  maxAttempts?: number
  cooldownMs?: number
  resumeAt?: string
  retryAfterSource?: 'server' | 'schedule' | string | null
}

export interface TokenUsageSummary {
  promptTokens: number
  completionTokens: number
  totalTokens: number
  cacheHitTokens?: number
}

export type RevisionSelection = { provider: LLMProvider; model: string; useSavedConnection?: boolean }
export type EditorModelSelection = RevisionSelection & { siwcProfileId?: string }

export type RevisionAction = 'pause' | 'resume' | 'archive' | 'apply' | 'repair' | 'decide' | 'restore' | 'continue-round'
export type RevisionAmendment = { before: string; after: string; evidence: string }
export type RevisionActionPayload =
  | { chapters: number[]; note: string; amendment?: RevisionAmendment }
  | { editor?: RevisionSelection; verifier?: RevisionSelection }
  | { decisions: Record<string, string> }
  | { chapter: number; field: 'title' | 'content'; text: string; evidence: string }
  | { turn: number }
  | { candidateTurn: number; candidateHash: string; force?: boolean }

export type RevisionGraphNodeId =
  | 'prepare'
  | 'audit'
  | 'ledger'
  | 'edit'
  | 'hard'
  | 'review'
  | 'repair'
  | 'finish'

export type RevisionLoopKind =
  | 'none'
  | 'semantic_delta'
  | 'auto_repair'
  | 'manual_repair'
  | 'evaluation_round'
  | 'restore'
  | 'author_decision'

export interface RevisionPassInfo {
  turn: number
  attempt: number
  ledgerVersion: number
  autoAmendments: number
  loopKind: RevisionLoopKind
  loopReason: string | null
  stagePass: number
  reviewScope: 'full' | 'incremental'
  affectedCount: number
}

export interface RevisionStageBar {
  stage: RevisionRun['stage']
  node: RevisionGraphNodeId
  label: string
  done: number
  total: number
  unit: 'batch' | 'step'
  status: 'running' | 'completed' | 'paused' | 'waiting' | 'error' | 'pending'
}

export interface RevisionVisualNode {
  id: RevisionGraphNodeId
  label: string
  visits: number
}

export interface RevisionVisualEdge {
  id: string
  from: RevisionGraphNodeId | 'start'
  to: RevisionGraphNodeId
  visits: number
}

export interface RevisionActiveUnit {
  slot: string
  stage: RevisionRun['stage']
  kind: 'audit' | 'ledger' | 'edit' | 'review' | 'join' | 'hard'
  chapters: number[]
  startedAt: string
}

export type RevisionChapterVisualState =
  | 'source_defect'
  | 'needs_review'
  | 'reviewed'
  | 'changed'
  | 'edited'
  | 'audited'
  | 'pending'

export interface RevisionVisualStats {
  chapterCount: number
  changedCount: number
  targetedCount: number
  findingCount: number
  stateCounts: Partial<Record<RevisionChapterVisualState, number>>
}

export interface RevisionVisualVolume extends RevisionVisualStats {
  number: number
  start: number
  end: number
}

export interface RevisionVisualChapter {
  chapter: number
  volume: number | null
  state: RevisionChapterVisualState
  targeted: boolean
  changed: boolean
  changeCount: number
  findingCount: number
  titleChanged: boolean
  beforeChars: number
  afterChars: number
}

export interface RevisionTimelineEvent {
  type: string
  node: RevisionGraphNodeId
  stage: RevisionRun['stage']
  at: string | null
  progressSeq: number
  turn: number
  attempt: number
  ledgerVersion: number
  loopKind: RevisionLoopKind
}

export interface RevisionVisualSnapshot {
  runId: string
  jobId: string
  workflowVersion: 2
  status: RevisionRun['status']
  stage: RevisionRun['stage']
  updatedAt: string | null
  progressSeq: number
  ownerEpoch: number
  liveSeq: number
  activeKnown: boolean
  overallProgress: number
  stageBar: RevisionStageBar
  passInfo: RevisionPassInfo
  graph: {
    activeNode: RevisionGraphNodeId | null
    activeEdge?: string | null
    lastNode: RevisionGraphNodeId | null
    lastEdge?: string | null
    errorNode: RevisionGraphNodeId | null
    countQuality: 'exact' | 'inferred'
    nodes: RevisionVisualNode[]
    edges: RevisionVisualEdge[]
  }
  activeUnits: RevisionActiveUnit[]
  summary: RevisionVisualStats
  volumes: RevisionVisualVolume[]
  chapters: RevisionVisualChapter[]
  timeline: {
    countQuality: 'exact' | 'inferred'
    truncated: boolean
    totalEvents: number
    events: RevisionTimelineEvent[]
  }
}

export interface RevisionChapterDetail {
  runId: string
  jobId: string
  chapter: number
  volume: number | null
  turn: number
  attempt: number
  ledgerVersion: number
  progressSeq: number
  state: RevisionChapterVisualState
  active: boolean
  targeted: boolean
  originalTitle: string
  currentTitle: string
  titleChanged: boolean
  beforeChars: number
  afterChars: number
  charDelta: number
  changed: boolean
  diffBasis: 'previous_candidate' | 'effective_source' | 'snapshot'
  decisions: Array<{
    id: string
    decision: string
    reason: string
    chapters: number[]
    quote?: string | null
  }>
  changes: Array<{
    chapter?: number
    field: 'title' | 'content'
    reason: string
    before?: string
    after?: string
  }>
  findings: Array<{
    priority: 'P0' | 'P1' | 'P2'
    origin: string
    problem: string
    quote?: string | null
    pendingVerification?: boolean
  }>
  repairReviews: Array<{
    priority: 'P0' | 'P1' | 'P2'
    status: string
    problem: string
    reason: string
    proof?: { quote?: string } | null
  }>
  validationPending: Array<{
    stage?: string
    id?: string
    chapter?: number
    field?: string
    reason?: string
    anchor?: string
    chapters?: number[]
    issueIds?: string[]
  }>
  sourceDefects: Array<{ chapter: number; field: 'title' | 'content' }>
  diffPreview: {
    truncated: boolean
    totalHunks: number
    hunks: Array<{
      kind: 'replace' | 'insert' | 'delete' | 'title'
      before: string
      after: string
      beforeStart: number
      afterStart: number
    }>
  }
}

export interface RevisionRun {
  id: string
  jobId: string
  status: 'running' | 'paused' | 'error' | 'ready' | 'needs_review' | 'waiting_author' | 'waiting_source' | 'applied' | 'archived'
  stage: 'prepare' | 'audit' | 'ledger' | 'edit' | 'hard' | 'review' | 'repair' | 'recheck' | 'hotfix' | 'hotcheck' | 'finish'
  workflowVersion?: 1 | 2
  ledgerVersion?: number
  reprocessBatches?: number | null
  reviewScope?: 'full' | 'incremental'
  affectedChapters?: number[]
  candidateTurn?: number
  candidateHash?: string
  cycleBaseTurn?: number
  candidateHistory?: number[]
  sourceDefects?: Array<{ chapter: number; field: 'title' | 'content' }>
  pendingDecisions?: Array<{ id: string; problem: string; chapters: number[]; options: string[]; evidence: Array<{ chapter: number; quote: string }> }>
  done: number
  total: number
  progressSeq?: number
  overallTurn?: number
  overallHighWater?: number
  overallProgress?: number
  ownerEpoch?: number
  passInfo?: RevisionPassInfo
  stageBar?: RevisionStageBar
  chapterCount: number
  changedCount: number
  blockingCount: number
  remainingIssueCounts?: { P0: number; P1: number; P2: number }
  reviewedIssues?: number
  reportIssueCount?: number
  auditBlindChapters?: number[]
  volumes: Array<{ number: number; start: number; end: number }>
  editor: RevisionSelection
  verifier: RevisionSelection
  hasLedger?: boolean
  hasCandidate?: boolean
  isMock: boolean
  pauseRequested?: boolean
  error?: string | null
  updatedAt?: string
  failureEvent?: string | null
  blockers?: Array<{ chapter?: number | null; problem: string }>
}

export interface JobRecord {
  id: string
  title?: string
  premise: string
  genre: string
  pov: POVType
  targetWords: number
  totalChapters: number
  status: JobStatus
  stage?: string
  progress?: number
  currentChapter?: number
  completedChapters?: number
  totalWords?: number
  tokenUsage?: TokenUsageSummary
  tokenUsageByModel?: Record<string, TokenUsageSummary>
  stageStats?: Record<string, StageStat>
  autoResumeOnRateLimit?: boolean
  autoRetryState?: AutoRetryState | null
  auditGate?: AuditGate | null
  topicPackage?: TopicPackage | null
  inspirationMode?: string | null
  memeLevel?: MemeLevel
  memeSourceMode?: MemeSourceMode
  error?: string | JobErrorObject | null
  lastError?: string | JobErrorObject | null
  logs?: JobLogEntry[]
  checkpoint?: Record<string, unknown> | null
  canonicalFacts?: CanonicalFacts | null
  repairLogs?: RepairLogEntry[]
  auditReport?: AuditReport | null
  auditRepairs?: Record<string, number> | null
  evaluationStatus?: 'running' | 'completed' | 'error' | null
  evaluationProgress?: string
  evaluationCheckpoint?: {
    mode: 'full' | 'flash_only' | 'pro_only'
    stage: 'flash' | 'pro' | 'finalizing'
    totalBatches: number
    completedBatches: number
    updatedAt: string
    selection?: {
      flashProvider: LLMProvider
      flashModel: string
      proProvider: LLMProvider
      proModel: string
      useSavedFlashConnection?: boolean
      useSavedProConnection?: boolean
    } | null
  } | null
  evaluationReport?: BookEvaluationReport | null
  arcPlans?: ArcPlan[]
  bookPlan?: BookPlan | null
  writingProfile?: WritingProfile | null
  createdAt?: string
  updatedAt?: string
  llmConfig?: LLMConfig
}

export interface DimensionScoreItem {
  score: number
  chapterNumber?: number
  evidence?: string
  comment?: string
  fixAdvice?: string
}

export interface AiFlavorIssueItem {
  id: string
  chapterNumber: number
  category:
    | 'over_explaining'
    | 'formulaic_reaction'
    | 'shared_voice'
    | 'static_situation'
    | 'repetitive_hooks'
    | 'inconsistent_details'
    | string
  quote: string
  impact: string
  priority: 'P0' | 'P1' | 'P2' | string
  suggestion: string
  resolved?: boolean
}

export interface BookEvaluationReport {
  evaluatedAt?: string
  sourceHash?: string
  mode?: string
  models?: {
    flash?: string | null
    pro?: string | null
  }
  bookTitle?: string
  totalChapters?: number
  totalWords?: number
  deterministicSignals?: {
    totalChapters?: number
    reactionStats?: Record<string, { totalCount: number; chapterCount: number; sampleChapters: number[] }>
    endingHookStats?: Record<string, { count: number; chapters: number[] }>
  }
  overallSummary?: string
  readiness?: 'ready_to_submit' | 'revise_recommended' | 'major_rework' | string
  topVerdicts?: {
    openingHook?: { verdict?: string; summary?: string }
    middlePacing?: { verdict?: string; summary?: string }
    endingPayoff?: { verdict?: string; summary?: string }
  } | null
  blindReaderFirst3Chapters?: {
    whyKeepReading?: Array<{ chapterNumber?: number; quote?: string; reason?: string }>
    whereToSkip?: Array<{ chapterNumber?: number; quote?: string; reason?: string }>
  } | null
  sixDimensions?: {
    sellingPointAndOpening?: DimensionScoreItem
    worldSettingAndCausality?: DimensionScoreItem
    characterAndChoices?: DimensionScoreItem
    plotAndPacing?: DimensionScoreItem
    foreshadowingAndEnding?: DimensionScoreItem
    styleAndReadability?: DimensionScoreItem
  } | null
  batchSummaries?: Array<{
    batchRange?: string
    timelineSummary?: string
    situationDelta?: string
    endingHookSummary?: Array<{ chapterNumber?: number; hookType?: string }>
    extractedSettings?: string[]
  }>
  aiFlavorIssues?: AiFlavorIssueItem[]
  rewritePlan?: string[]
  lastDeAiAt?: string
}

export interface EvaluationRoundSummary {
  evaluatedAt?: string
  issues: Record<'P0' | 'P1' | 'P2', number>
  scores: Partial<Record<keyof NonNullable<BookEvaluationReport['sixDimensions']>, number>>
  models?: BookEvaluationReport['models']
  mode?: string
}

export interface CandidateEvaluationRound {
  turn: number
  status: 'running' | 'paused' | 'error' | 'completed'
  progress?: string
  error?: string
  done: number
  total?: number
  stage?: 'flash' | 'pro' | 'finalizing'
  overallProgress?: number
  progressSeq?: number
  evaluationGeneration?: number
  updatedAt?: string
  selection: { flash: RevisionSelection; pro: RevisionSelection }
  summary?: EvaluationRoundSummary | null
  report?: BookEvaluationReport | null
  isMock?: boolean
}

export interface BoundaryChangeRecord {
  planRef: string
  result: string
  quote: string
}

export interface ChapterVerification {
  passed?: boolean
  summary?: string
  boundaryChanges?: BoundaryChangeRecord[]
  budgetMeta?: {
    budget?: number
    used?: number
    expanded?: boolean
  }
  [key: string]: unknown
}

export interface TitleConflictItem {
  titleExpr?: string
  titleValue?: string
  unit?: string
  bodyValues?: string[]
  bodyExprs?: string[]
  preferredExpr?: string | null
  reason?: string
}

export interface ChapterTitleCheck {
  planned?: string
  final?: string
  method?: 'local' | 'llm' | 'strip' | string
  conflicts?: TitleConflictItem[]
}

export interface WritingProfile {
  reasoningHeavy?: boolean
  score?: number
  signals?: string[]
}

export interface ChapterRecord {
  chapterNumber: number
  title?: string
  content: string
  wordCount?: number
  summary?: string
  status?: string
  verified?: boolean
  factsStale?: boolean
  verification?: ChapterVerification | null
  titleCheck?: ChapterTitleCheck | null
  authorEdited?: boolean
  repairCount?: number
  issues?: string[]
  updatedAt?: string
  version?: string
}

export type DownstreamAuditIssue =
  | string
  | {
      severity?: 'error' | 'warning' | 'info' | string
      category?: string
      message?: string
      quote?: string
      suggestion?: string
    }

export interface DownstreamAffectedChapter {
  chapterNumber: number
  issues: DownstreamAuditIssue[]
  summary?: string
}

export interface DownstreamAuditResult {
  changedFromChapter: number
  checkedCount: number
  affectedChapters: DownstreamAffectedChapter[]
}

export interface DownstreamCheckError {
  code: string
  message: string
  retryable: boolean
  staleChapters?: number[]
}

export type DownstreamCheckState =
  | {
      status: 'not_requested'
      chapterVersion: string
      error: null
    }
  | {
      status: 'succeeded'
      chapterVersion: string
      error: null
    }
  | {
      status: 'failed'
      chapterVersion: string | null
      error: DownstreamCheckError
    }

export interface UpdateChapterResponse {
  chapter: ChapterRecord
  verification?: ChapterVerification | null
  downstreamAudit?: DownstreamAuditResult | null
  downstreamCheck?: DownstreamCheckState
}

export interface RecheckDownstreamResponse {
  downstreamCheck: DownstreamCheckState
  downstreamAudit: DownstreamAuditResult | null
}

export interface FactEntry {
  key?: string
  name?: string
  description?: string
  status?: string
  location?: string
  holder?: string
  knownBy?: string[]
  severity?: string
  sourceChapter?: number
  updatedChapter?: number
  [key: string]: unknown
}

export interface IdentityAliasLock {
  character: string
  scope: string
  alias: string
}

export interface BoundaryLock {
  subject: string
  rule: string
  changeWhen: string | null
}

export interface AssetSetLock {
  name: string
  members: string[]
}

export interface CanonLocks {
  powerScale?: string
  currencyAndEra?: string
  worldTaboos?: string[]
  keyAssets?: string[]
  identityAliases?: IdentityAliasLock[]
  boundaries?: BoundaryLock[]
  assetSets?: AssetSetLock[]
}

export interface RetiredTactic {
  tactic: string
  whyFails: string
}

export interface VolumeEscalation {
  pressure?: string
  costAtRisk?: string
  retiredTactics?: RetiredTactic[]
  stageTransition?: string | null
}

export interface BookPlanVolume {
  volume?: number
  volumeNumber?: number
  title?: string
  chapters?: [number, number]
  startChapter?: number
  endChapter?: number
  summary?: string
  escalation?: VolumeEscalation | null
  [key: string]: unknown
}

export interface BookPlan {
  planVersion?: number
  title?: string
  logline?: string
  synopsis?: string
  canonLocks?: CanonLocks | null
  volumes?: BookPlanVolume[]
  volumeLadderStatus?: 'partial' | string
  degraded?: boolean
  [key: string]: unknown
}

export interface ArcVillainChip {
  villain: string
  newChips?: string[]
  exitPlan?: 'retain' | 'exit' | 'background' | string
}

export interface ArcPlan {
  arcIndex: number
  startChapter: number
  endChapter: number
  arcTitle: string
  arcGoal: string
  skeleton?: string[]
  villainChips?: ArcVillainChip[]
}

export interface StoryClock {
  day?: string
  season?: string
  timeOfDay?: string
  countdown?: string
  fieldChapters?: Partial<Record<'day' | 'season' | 'timeOfDay' | 'countdown', number>>
}

export interface LedgerBalanceChange {
  chapter: number
  value: string
  change?: string
}

export interface LedgerBalance {
  label: string
  value: string
  updatedAtChapter?: number
  recentChanges?: LedgerBalanceChange[]
}

export type StanceTier = 'hostile' | 'wary' | 'transactional' | 'ally' | 'intimate'

export interface CharacterRelationshipChange {
  change?: string
  sourceChapter?: number
  updatedAtChapter?: number
}

export interface CharacterStateEntry {
  sourceChapter?: number
  lastSeenChapter?: number
  updatedAtChapter?: number
  currentGoal?: string | null
  emotion?: string | null
  stance?: string | null
  relationships?: Record<string, CharacterRelationshipChange>
  stanceTier?: StanceTier
  stanceTierChapter?: number
  knownFacts?: string[]
  knownFactChapters?: Record<string, number>
  storyRelationships?: Record<string, CharacterRelationshipChange>
}

export interface ArcEvidenceItem {
  chapter?: number
  text?: string
  quote?: string
}

export interface ArcDriftCheck {
  chapter: number
  kind: 'value' | 'clock' | 'canon' | 'character_ooc' | string
  issue: string
  fixHint: string
  quote: string
}

export interface ArcVolumeProgress {
  escalation?: string
  cost?: string
  retiredReused?: string[]
}

export interface ArcSubplotClosure {
  id: string
  status: 'resolved' | 'dropped' | string
  quote?: string
}

export type DriftLedgerStatus = 'open' | 'repaired' | 'deferred' | 'dismissed'

export interface DriftLedgerEntry {
  id: string
  arc?: number
  chapter: number
  kind: 'value' | 'clock' | 'canon' | 'character_ooc' | string
  issue: string
  fixHint?: string
  quote?: string
  status: DriftLedgerStatus | string
  reason?: string
  autoRepairAttempts?: number
  detectedSourceHash?: string
  detectedAt?: string
  resolution?: {
    by?: 'auto' | 'human' | string
    at?: string
    patchReason?: string
  } | null
}

export interface ArcDriftRepairState {
  state?: 'pending' | 'done' | string
  tries?: number
  round?: number
  chapters?: number[]
  at?: string
}

export interface ArcSummary {
  arc?: number
  startChapter: number
  endChapter: number
  sourceHash?: string
  mainline: string
  themes?: string[]
  skeleton?: string[]
  shape?: string
  volumeProgress?: ArcVolumeProgress | null
  subplotClosures?: ArcSubplotClosure[]
  turningPoints?: Array<{ chapter?: number; text?: string }>
  usedBeats?: ArcEvidenceItem[]
  usedHooks?: ArcEvidenceItem[]
  villainStatus?: string
  driftChecks?: ArcDriftCheck[]
  driftRepair?: ArcDriftRepairState | null
  needsReviewChapters?: number[]
}

export interface VolumeSummary {
  volume?: number
  startChapter: number
  endChapter: number
  sourceHash?: string
  mainline: string
  turningPoints?: Array<{ chapter?: number; text?: string }>
  needsReviewChapters?: number[]
}

export interface CanonicalFacts {
  characters?: Record<string, FactEntry> | FactEntry[]
  injuries?: Record<string, FactEntry> | FactEntry[]
  timeline?: FactEntry[] | Record<string, FactEntry>
  items?: Record<string, FactEntry> | FactEntry[]
  secrets?: Record<string, FactEntry> | FactEntry[]
  locations?: Record<string, FactEntry> | FactEntry[]
  foreshadowing?: Record<string, FactEntry> | FactEntry[]
  relations?: Record<string, FactEntry> | FactEntry[]
  storyClock?: StoryClock | null
  ledgerBalances?: LedgerBalance[]
  characterStates?: Record<string, CharacterStateEntry>
  arcSummaries?: ArcSummary[]
  volumeSummaries?: VolumeSummary[]
  driftLedger?: DriftLedgerEntry[]
  factHistory?: Array<{
    chapter?: number
    type?: string
    action?: string
    summary?: string
    timestamp?: string
    [key: string]: unknown
  }>
}

export interface RepairIssueItem {
  type?: string
  severity?: string
  message?: string
  sourceChapter?: number
}

export interface RepairLogEntry {
  id?: string
  chapterNumber?: number
  attempt?: number
  issues?: Array<string | RepairIssueItem>
  citedChapters?: number[]
  action?: string
  resolved?: boolean
  message?: string
  timestamp?: string
  ts?: string
  [key: string]: unknown
}

export interface SSELogItem {
  id: string
  type: string
  message: string
  chapterNumber?: number
  stage?: string
  timestamp: string
  raw?: unknown
}

export interface AcceptanceTestResult {
  id: string
  name?: string
  passed: boolean
  jobId?: string
  durationMs?: number
  summary?: string
  details?: unknown
  error?: string
}

export type MemeStatus = 'active' | 'pending_verification' | 'rejected_old' | 'expired'

export interface MemeSyncMeta {
  lastSuccessAt?: string | null
  lastAttemptAt?: string | null
  lastSyncedUpdatedAt?: string | null
  overlapMs?: number
  autoRefreshIntervalMs?: number
  usingCache?: boolean
  lastError?: string | null
  retryCount?: number
  lastSyncAdded?: number
  lastSyncUpdated?: number
  totalEntries?: number
}

export interface MemeCounts {
  all: number
  active: number
  pending_verification: number
  rejected_old: number
  expired: number
}

export interface MemeEntry {
  slug: string
  title: string
  summary?: string
  tags?: string[]
  aliases?: string[]
  mergedSlugs?: string[]
  sourceUrl?: string
  updatedAt?: string
  earliestSpreadAt?: string | null
  heatEvidenceUrls?: string[]
  independentCreatorsCount?: number
  hasHotListRecord?: boolean
  verifiedAt?: string | null
  status: MemeStatus
  statusReason?: string
}
