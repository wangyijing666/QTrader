import { get, post, put, TIMEOUT } from './client'
import type { DataSourceConfig } from '@/types'

export interface RotationConcept { code: string; name: string }
export interface ConceptPoolSettings {
  current: RotationConcept[]
  scheduled: RotationConcept[]
  effective_date: string
  revision: number
}
const poolEndpoint = '/api/local/settings/rotation-concepts'
export const getConceptPool = () => get<ConceptPoolSettings>(poolEndpoint)
export const getConceptDirectory = () => get<RotationConcept[]>(poolEndpoint + '/directory', undefined, TIMEOUT.SLOW)
export const saveConceptPool = (codes: string[], effective_date: string, revision: number) =>
  put<ConceptPoolSettings>(poolEndpoint, { codes, effective_date, revision })

export interface McpServerStatus {
  name: string
  label: string
  status: 'idle' | 'connecting' | 'ready' | 'failed'
  tool_count: number
  message: string
}

export interface McpStatus {
  enabled: boolean
  servers: McpServerStatus[]
}

export function getMcpStatus() {
  return get<McpStatus | null>('/api/local/settings/mcp', undefined, TIMEOUT.FAST)
}

export function retryMcpServer(name: string) {
  return post<McpServerStatus>('/api/local/settings/mcp/retry', { name }, TIMEOUT.FAST)
}

/** 读取数据源配置 */
export function getDataSourceSettings() {
  return get<DataSourceConfig>('/api/local/settings/data-source')
}

/** 更新数据源配置（当前仅 qmt_shared；响应含 active、connected、disabled） */
export function updateDataSource(data: {
  revision?: string
  active?: string
  qmt_shared?: Partial<Pick<DataSourceConfig['qmt_shared'], 'enabled' | 'auto_inject' | 'account_id' | 'request_timeout'>>
}) {
  return put<{
    revision?: string
    active?: string
    connected?: boolean
    disabled?: boolean
    account_changed?: boolean
    configuration_saved?: boolean
    reason_code?: string
  }>(
    '/api/local/settings/data-source', data,
  )
}

/** 单价块（元 / 百万 tokens） */
export interface PricingBlock {
  input_cache_hit_per_1m?: number
  input_cache_miss_per_1m?: number
  output_per_1m?: number
  input_per_1k?: number
  output_per_1k?: number
}

/** 单个模型的定价配置：峰谷或统一价 */
export interface PricingModel extends PricingBlock {
  timezone?: string
  peak_days?: number[]
  peak_periods?: Array<{ start: string; end: string }>
  holidays?: string[]
  peak?: PricingBlock
  off_peak?: PricingBlock
}

export interface ModelPricingSettings {
  model: {
    provider: string
    base_url: string
    model_name: string
    /** 脱敏值，仅用于展示；保存时原样回传 = 不修改 */
    api_key: string
    api_key_set: boolean
  }
  pricing_currency: 'CNY'
  currency_options: string[]
  pricing: Record<string, PricingModel>
  restart_required: boolean
}

/** 读取模型本体与价格表 */
export function getModelPricing() {
  return get<ModelPricingSettings>('/api/local/settings/model-pricing')
}

/** 更新模型本体与价格表；价格刷新看板生效，模型本体需重启后端 */
export function updateModelPricing(data: {
  model?: Partial<ModelPricingSettings['model']>
  pricing_currency?: 'CNY'
  pricing?: Record<string, PricingModel>
}) {
  return put<ModelPricingSettings>('/api/local/settings/model-pricing', data)
}

/** 上游模型列表结果（ok=false 表示这次没获取到，reason 可直接展示） */
export interface ModelListResult {
  ok: boolean
  models: string[]
  reason: string
}

/** 一键获取上游可用模型名（用已保存的 base_url + API Key） */
export function listAvailableModels() {
  return get<ModelListResult>('/api/local/settings/models', undefined, TIMEOUT.SLOW)
}

/** registry 价格结果：已换算成 CNY 的统一价条目；拿不到为 ok=false */
export interface ModelPriceResult {
  ok: boolean
  currency: 'CNY'
  source_currency: 'USD'
  rate: number
  models: Record<string, PricingBlock>
  reason: string
}

/** 自动获取价格（models.dev → 按汇率换算成 CNY） */
export function listModelPrices(rate?: number) {
  return get<ModelPriceResult>(
    '/api/local/settings/models/pricing',
    rate === undefined ? undefined : { rate },
    TIMEOUT.SLOW,
  )
}
