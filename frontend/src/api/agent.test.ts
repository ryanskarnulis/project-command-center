import { beforeEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from './client'
import { postMessage } from './agent'

vi.mock('./client', () => ({ apiClient: vi.fn() }))

const sent = () => JSON.parse(vi.mocked(apiClient).mock.calls[0][1]?.body as string)

describe('postMessage', () => {
  beforeEach(() => {
    vi.mocked(apiClient).mockReset().mockResolvedValue({})
  })

  it('sends only the words for a typed message', async () => {
    await postMessage(3, 'hello')
    expect(vi.mocked(apiClient).mock.calls[0][0]).toBe('/api/agent/conversations/3/messages')
    expect(sent()).toEqual({ content: 'hello' })
  })

  it('sends the voice client heard report in snake case beside the words (#561)', async () => {
    await postMessage(3, 'no, sunday', {
      heard: { playedMs: 1000, totalMs: 4000, heardChars: 25, totalChars: 100 },
    })
    expect(sent()).toEqual({
      content: 'no, sunday',
      heard: { played_ms: 1000, total_ms: 4000, heard_chars: 25, total_chars: 100 },
    })
  })

  it('keeps the unknowns the browser could not tell as null', async () => {
    await postMessage(3, 'what?', {
      heard: { playedMs: 900, totalMs: null, heardChars: null, totalChars: 40 },
    })
    expect(sent().heard).toEqual({
      played_ms: 900,
      total_ms: null,
      heard_chars: null,
      total_chars: 40,
    })
  })
})
