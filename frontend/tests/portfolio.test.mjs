import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createServer } from 'vite'

globalThis.localStorage = { getItem: () => null }
const server = await createServer({server: {middlewareMode: true, ws: false}, appType: 'custom'})
const { createPortfolioSaver } = await server.ssrLoadModule('/src/lib/api.ts')
const { createInvestmentItem, createSnapshotFromPrevious, investmentItemCost } =
  await server.ssrLoadModule('/src/lib/investments.ts')
const originalFetch = globalThis.fetch

try {
  await test('Existing IDs and exact costs survive normalization, copied snapshots get fresh IDs', () => {
    const holding = createInvestmentItem({
      id: 'vfv', symbol: 'VFV.TO', type: 'ETF', account: 'WS-TFSA',
      shares: 14.123456, costBasis: 114.36, totalCost: '1615.02',
    })
    assert.equal(holding.id, 'vfv')
    assert.equal(holding.account, 'WS-TFSA')
    assert.equal(holding.shares, 14.123456)
    assert.equal(investmentItemCost(holding), 1615.02)
    const copy = createSnapshotFromPrevious({ items: [holding], currency: 'CAD' })
    assert.notEqual(copy.items[0].id, holding.id)
    assert.equal(investmentItemCost(copy.items[0]), 1615.02)
    const closed = createInvestmentItem({ ...holding, shares: 0, unitPrice: 142, costBasis: 0, totalCost: '0' })
    assert.equal(closed.costBasis, 0)
    assert.equal(investmentItemCost(closed), 0)
  })

  await test('Concurrent quote changes serialize saves using only acknowledged revisions', async () => {
    const revisions = []
    globalThis.fetch = async (_, request) => {
      const { revision } = JSON.parse(request.body)
      revisions.push(revision)
      return { ok: true, json: async () => ({ revision: 'r' + (Number(revision.slice(1)) + 1) }) }
    }
    const save = createPortfolioSaver('r17')
    await Promise.all([save({ snapshots: [] }), save({ snapshots: [] })])
    assert.deepEqual(revisions, ['r17', 'r18'])
  })

  await test('Stale saves never retry with the revision from a conflict', async () => {
    let requests = 0
    globalThis.fetch = async () => {
      requests++
      return { ok: false, status: 409, json: async () => ({ revision: 'r18' }) }
    }
    const save = createPortfolioSaver('r17')
    await assert.rejects(save({ snapshots: [] }), /Reload/)
    await assert.rejects(save({ snapshots: [] }), /Reload/)
    assert.equal(requests, 1)
  })
} finally {
  globalThis.fetch = originalFetch
  await server.close()
}
