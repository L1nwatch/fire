import type { FinanceState } from './finance'
import type { InvestmentState } from './investments'

const apiBase = import.meta.env.VITE_API_BASE ?? ''

export async function fetchFinanceState(): Promise<FinanceState> {
  const response = await fetch(`${apiBase}/api/finance`)
  if (!response.ok) {
    throw new Error(`Failed to load finance data: ${response.status}`)
  }
  return (await response.json()) as FinanceState
}

export async function saveFinanceStateToDb(state: FinanceState): Promise<void> {
  const response = await fetch(`${apiBase}/api/finance`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(state),
  })
  if (!response.ok) {
    throw new Error(`Failed to save finance data: ${response.status}`)
  }
}

export async function fetchInvestmentState(): Promise<InvestmentState> {
  const response = await fetch(`${apiBase}/api/investments`)
  if (!response.ok) {
    throw new Error(`Failed to load investments: ${response.status}`)
  }
  return (await response.json()) as InvestmentState
}

export async function saveInvestmentStateToDb(state: InvestmentState): Promise<void> {
  const response = await fetch(`${apiBase}/api/investments`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(state),
  })
  if (!response.ok) {
    throw new Error(`Failed to save investments: ${response.status}`)
  }
}

type PortfolioState = InvestmentState & { revision: string }

export async function fetchPortfolioState(): Promise<PortfolioState> {
  const response = await fetch(`${apiBase}/api/portfolio`)
  if (!response.ok) {
    throw new Error(`Failed to load portfolio: ${response.status}`)
  }
  return (await response.json()) as PortfolioState
}

// Quote refreshes may finish concurrently. Serialize each editor's saves and
// advance only on our own successful response. A conflict freezes the queue.
export function createPortfolioSaver(revision: string) {
  let pending = Promise.resolve()
  let conflict = false
  const reload = 'Portfolio changed elsewhere. Changes were not saved. Reload before editing again.'
  return (state: InvestmentState) => {
    const save = pending.then(async () => {
      if (conflict) throw new Error(reload)
      const response = await fetch(`${apiBase}/api/portfolio`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...state, revision }),
      })
      if (response.status === 409) {
        conflict = true
        throw new Error(reload)
      }
      if (!response.ok) throw new Error(`Failed to save portfolio: ${response.status}`)
      revision = (await response.json()).revision
    })
    pending = save.catch(() => {})
    return save
  }
}

export interface MarketQuote {
  symbol: string
  price: number
  currency: string
  source: string
}

export async function fetchLatestQuote(symbol: string): Promise<MarketQuote> {
  const response = await fetch(`${apiBase}/api/market/quote?symbol=${encodeURIComponent(symbol)}`)
  if (!response.ok) {
    throw new Error(`Failed to load quote for ${symbol}: ${response.status}`)
  }
  return (await response.json()) as MarketQuote
}

export interface MarketSentimentPoint {
  date: string
  value: number
}

export interface MarketSentimentSeries {
  name: string
  label: string
  latest: number | null
  latestDate: string | null
  fetchedAt?: string | null
  source: string | null
  points: MarketSentimentPoint[]
}

export interface MarketSentimentState {
  vxn: MarketSentimentSeries
  fearGreed: MarketSentimentSeries
  errors: string[]
  cached?: boolean
}

export async function fetchMarketSentiment(options: { refresh?: boolean } = {}): Promise<MarketSentimentState> {
  const suffix = options.refresh ? '?refresh=true' : ''
  const response = await fetch(`${apiBase}/api/market/sentiment${suffix}`)
  if (!response.ok) {
    throw new Error(`Failed to load market sentiment: ${response.status}`)
  }
  return (await response.json()) as MarketSentimentState
}
