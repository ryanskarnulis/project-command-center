import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { getConversation, listConversations, postMessage } from '../../api/agent'
import { RequireRouteId } from '../../routes/RequireRouteId'
import type { AgentMessage, Conversation, ConversationDetail, MessageExchange } from '../../types/agent'
import { stopPlayback, takeHeard } from '../../voice/tts'
import type { SpeechEvents, Vad } from '../../voice/vad'
import { AgentPage } from './AgentPage'
import { dismissDeleteUndo } from './deleteUndoStore'
import { resetInFlightRuns } from './inFlightRunStore'

/* Barge-in on the page (#561). The vendored MicButton and tts.ts are the REAL
 * modules over a fake <audio> element and fetch; only the VAD (no AudioWorklet
 * in jsdom), transcription and the agent API are stubbed. The report the voice
 * client keeps of a cut-off reply must ride the next spoken message, on the
 * desktop tree and the phone tree alike, and never a typed one. Whether the
 * speaker's own voice trips the mic is not something jsdom can judge. */

const transcribe = vi.hoisted(() => vi.fn())
const createVad = vi.hoisted(() => vi.fn())
vi.mock('../../voice/api', () => ({ transcribe }))
vi.mock('../../voice/vad', () => ({ createVad }))
vi.mock('../../voice/wav', () => ({ encodeWav: () => new Blob(['wav']) }))
vi.mock('../../voice/tts', async () => ({
  ...(await vi.importActual<typeof import('../../voice/tts')>('../../voice/tts')),
  unlockAudio: vi.fn(),
}))
vi.mock('../../api/agent', () => ({
  cancelRun: vi.fn(),
  createConversation: vi.fn(),
  deleteConversation: vi.fn(),
  getConversation: vi.fn(),
  listConversations: vi.fn(),
  postMessage: vi.fn(),
  renameConversation: vi.fn(),
  restoreConversation: vi.fn(),
}))

class FakeURL extends URL {
  static createObjectURL = vi.fn(() => 'blob:fake')
  static revokeObjectURL = vi.fn()
}

const play = vi.fn()
const audio: FakeAudio[] = []

class FakeAudio {
  src = ''
  currentTime = 0
  duration = NaN
  paused = true
  onended: (() => void) | null = null
  onerror: (() => void) | null = null
  onplaying: (() => void) | null = null
  play = play
  pause = vi.fn()
  constructor() {
    audio.push(this)
  }
}

const vad: Vad = { pause: vi.fn(), resume: vi.fn(), destroy: vi.fn() }
let events: SpeechEvents

class FakeMediaRecorder {}

const REPLY = 'x'.repeat(100)

const conversation: Conversation = {
  id: 8,
  title: 'Barge-in',
  created_at: '2026-09-10T09:00:00Z',
  updated_at: '2026-09-10T10:00:00Z',
}

const detail: ConversationDetail = {
  ...conversation,
  messages: [],
  message_count: 0,
  has_more: false,
  run_in_flight: false,
  run_started_at: null,
}

function message(overrides: Partial<AgentMessage>): AgentMessage {
  return {
    id: 1,
    conversation_id: 8,
    role: 'user',
    content: 'hello',
    tool_calls: null,
    stop_reason: null,
    created_at: '2026-09-10T10:00:00Z',
    ...overrides,
  }
}

const exchange = (words: string): MessageExchange => ({
  user_message: message({ id: 10, content: words }),
  assistant_message: message({ id: 11, role: 'assistant', content: REPLY, stop_reason: 'completed' }),
})

const media = (mobile: boolean) =>
  vi.fn(() => ({ matches: mobile, addEventListener: vi.fn(), removeEventListener: vi.fn() }))

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  // Barge-in is off by default; these tests exercise it turned on.
  localStorage.setItem('agent-barge-in', 'on')
  dismissDeleteUndo()
  resetInFlightRuns()
  if (audio[0]) Object.assign(audio[0], { src: '', currentTime: 0, duration: NaN, onended: null })
  play.mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('Audio', FakeAudio)
  vi.stubGlobal('URL', FakeURL)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(new Blob([new Uint8Array([1])]))))
  vi.stubGlobal('MediaRecorder', FakeMediaRecorder)
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: vi.fn() } })
  createVad.mockReset().mockImplementation(async (e: SpeechEvents) => {
    events = e
    return vad
  })
  vi.mocked(listConversations).mockResolvedValue([conversation])
  vi.mocked(getConversation).mockResolvedValue(detail)
  vi.mocked(postMessage).mockImplementation(async (_id, words) => exchange(words))
  HTMLDialogElement.prototype.showModal ??= function (this: HTMLDialogElement) { this.setAttribute('open', '') }
  HTMLDialogElement.prototype.close ??= function (this: HTMLDialogElement) { this.removeAttribute('open') }
})

afterEach(() => {
  stopPlayback()
  // A test that ended mid-reply leaves its report behind; it is not the next one's.
  takeHeard()
  vi.unstubAllGlobals()
  Reflect.deleteProperty(navigator, 'mediaDevices')
})

async function openPage() {
  render(
    <MemoryRouter initialEntries={['/agent/8']}>
      <Routes>
        <Route
          path="/agent/:conversationId"
          element={
            <RequireRouteId param="conversationId">
              <AgentPage />
            </RequireRouteId>
          }
        />
      </Routes>
    </MemoryRouter>,
  )
  await waitFor(() => expect(getConversation).toHaveBeenCalled())
}

async function startTalking() {
  fireEvent.click(await screen.findByRole('button', { name: 'Start voice conversation' }))
  await waitFor(() => expect(createVad).toHaveBeenCalled())
  await act(async () => {})
}

async function say(text: string) {
  transcribe.mockResolvedValueOnce(text)
  await act(async () => {
    events.onSpeechEnd(new Float32Array(16))
  })
}

/** The first reply plays; the person speaks over it a quarter of the way in. */
async function cutTheReplyAQuarterIn() {
  await say('what is on saturday')
  await waitFor(() => expect(play).toHaveBeenCalled())
  audio[0].duration = 4
  audio[0].currentTime = 1
  act(() => events.onSustainedSpeech!())
  await act(async () => {})
}

describe.each([
  ['desktop', false],
  ['phone', true],
])('AgentPage (%s): the heard report (#561)', (_name, mobile) => {
  beforeEach(() => {
    vi.stubGlobal('matchMedia', media(mobile))
  })

  it('talking over a reply sends how much was heard with the next spoken message', async () => {
    await openPage()
    await startTalking()
    expect(createVad.mock.calls[0][0].onSustainedSpeech).toBeTypeOf('function')

    await cutTheReplyAQuarterIn()
    expect(audio[0].pause).toHaveBeenCalled()
    // The first message answered nothing that was cut: no report.
    expect(vi.mocked(postMessage).mock.calls[0][2]).toBeUndefined()

    await say('no, sunday')
    await waitFor(() => expect(postMessage).toHaveBeenCalledTimes(2))
    expect(postMessage).toHaveBeenNthCalledWith(2, 8, 'no, sunday', {
      heard: { playedMs: 1000, totalMs: 4000, heardChars: 25, totalChars: 100 },
    })
  })

  it('the report is for one message: the one after it carries none', async () => {
    await openPage()
    await startTalking()
    await cutTheReplyAQuarterIn()
    await say('no, sunday')
    await waitFor(() => expect(postMessage).toHaveBeenCalledTimes(2))
    // The reply to "no, sunday" plays to the end this time.
    await waitFor(() => expect(play).toHaveBeenCalledTimes(2))
    act(() => audio[0].onended?.())
    await act(async () => {})

    await say('thanks')
    await waitFor(() => expect(postMessage).toHaveBeenCalledTimes(3))
    expect(vi.mocked(postMessage).mock.calls[2][2]).toBeUndefined()
  })

  it('a typed message never carries a report, even right after a cut-off reply', async () => {
    await openPage()
    await startTalking()
    await cutTheReplyAQuarterIn()

    const box = await screen.findByPlaceholderText(/message the agent/i)
    await userEvent.type(box, 'actually, sunday{Enter}')
    await waitFor(() => expect(postMessage).toHaveBeenCalledTimes(2))
    expect(postMessage).toHaveBeenNthCalledWith(2, 8, 'actually, sunday')
  })

  it('with barge-in off nothing is cut and no report is sent', async () => {
    localStorage.setItem('agent-barge-in', 'off')
    await openPage()
    await startTalking()
    expect(createVad.mock.calls[0][0].onSustainedSpeech).toBeUndefined()
    await say('what is on saturday')
    await waitFor(() => expect(play).toHaveBeenCalled())
    // The mic is shut while a reply plays: it plays to the end, then they speak.
    act(() => audio[0].onended?.())
    await act(async () => {})
    await say('no, sunday')
    await waitFor(() => expect(postMessage).toHaveBeenCalledTimes(2))
    expect(vi.mocked(postMessage).mock.calls[1][2]).toBeUndefined()
  })
})
