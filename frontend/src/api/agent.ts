import { apiClient } from './client'
import type {
  Conversation,
  ConversationDetail,
  MessageExchange,
  RunCancelResult,
} from '../types/agent'
import type { Heard } from '../voice/tts'

// Posting a message runs the agent loop synchronously on the local GPU: warm
// runs are seconds, but a cold model load is ~100 s before the first token.
// This is the outermost ceiling and must stay above nginx (300 s) and the
// backend run budget (240 s) so the backend always returns a real error first
// rather than the browser aborting a still-valid run.
const AGENT_RUN_TIMEOUT_MS = 330_000

export async function listConversations(
  params: { limit?: number; offset?: number } = {},
): Promise<Conversation[]> {
  const query = new URLSearchParams()
  if (params.limit !== undefined) query.set('limit', String(params.limit))
  if (params.offset !== undefined) query.set('offset', String(params.offset))
  const suffix = query.toString() === '' ? '' : `?${query.toString()}`
  return apiClient<Conversation[]>(`/api/agent/conversations${suffix}`)
}

export async function createConversation(): Promise<Conversation> {
  return apiClient<Conversation>('/api/agent/conversations', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
  })
}

/** One page of a conversation: the newest messages by default, or the page
 * immediately older than `before_id`. The server caps `limit` (#244). */
export async function getConversation(
  id: number,
  params: { limit?: number; before_id?: number } = {},
): Promise<ConversationDetail> {
  const query = new URLSearchParams()
  if (params.limit !== undefined) query.set('limit', String(params.limit))
  if (params.before_id !== undefined)
    query.set('before_id', String(params.before_id))
  const suffix = query.toString() === '' ? '' : `?${query.toString()}`
  return apiClient<ConversationDetail>(`/api/agent/conversations/${id}${suffix}`)
}

export async function deleteConversation(id: number): Promise<void> {
  await apiClient(`/api/agent/conversations/${id}`, { method: 'DELETE' })
}

/** Reverse a delete — the undo behind the phone's swipe-to-delete (M07f).
 * 404s unless the conversation is actually in the trash. */
export async function restoreConversation(id: number): Promise<Conversation> {
  return apiClient<Conversation>(`/api/agent/conversations/${id}/restore`, {
    method: 'POST',
  })
}

export async function renameConversation(
  id: number,
  title: string,
): Promise<Conversation> {
  return apiClient<Conversation>(`/api/agent/conversations/${id}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  })
}

/** How a message is sent. `heard` (#561) is the voice client's report of how
 * much of the last spoken reply the user heard before they talked over it:
 * only a spoken turn carries one, never a typed message. */
export interface SendOptions {
  heard?: Heard
}

/** A heard report as the API takes it: the voice client's fields, in snake case. */
function heardBody(heard: Heard) {
  return {
    played_ms: heard.playedMs,
    total_ms: heard.totalMs,
    heard_chars: heard.heardChars,
    total_chars: heard.totalChars,
  }
}

export async function postMessage(
  conversationId: number,
  content: string,
  options: SendOptions = {},
): Promise<MessageExchange> {
  const { heard } = options
  return apiClient<MessageExchange>(
    `/api/agent/conversations/${conversationId}/messages`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content, ...(heard ? { heard: heardBody(heard) } : {}) }),
      timeoutMs: AGENT_RUN_TIMEOUT_MS,
    },
  )
}

/** Ask the conversation's in-flight run to stop (#324). Returns at once; the
 * run stops at its next model/tool boundary and the pending `postMessage`
 * then resolves with a `cancelled` assistant turn. */
export async function cancelRun(conversationId: number): Promise<RunCancelResult> {
  return apiClient<RunCancelResult>(
    `/api/agent/conversations/${conversationId}/cancel`,
    { method: 'POST' },
  )
}
