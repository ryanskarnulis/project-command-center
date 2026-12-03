import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import {
  MessageSquarePlus,
  Pencil,
  SendHorizontal,
  Trash2,
  Ear,
  EarOff,
  Volume2,
  VolumeX,
} from 'lucide-react'
import { apiErrorMessage } from '../../api/errorMessage'
import { GlitchMark } from '../../components/GlitchMark'
import { useBargeIn } from '../../hooks/useBargeIn'
import { useMobileViewport } from '../../hooks/useMobileViewport'
import { fireAndForget } from '../../utils/async'
import { formatRelative } from '../../utils/dates'
import { MicButton } from '../../voice/MicButton'
import { MicHold } from '../../voice/MicHold'
import { playText, stopPlayback, type Heard } from '../../voice/tts'
import { ConversationTitleField } from './ConversationTitleField'
import { ConversationUndoBar } from './ConversationUndoBar'
import { MessageBubble } from './MessageBubble'
import { MobileAgent } from './mobile/MobileAgent'
import { PendingExchange } from './PendingExchange'
import { useConversation } from './useConversation'
import { useConversationDelete } from './useConversationDelete'
import { useConversations } from './useConversations'

export function AgentPage() {
  const params = useParams<{ conversationId?: string }>()
  const navigate = useNavigate()
  const activeId =
    params.conversationId !== undefined ? Number(params.conversationId) : null

  const list = useConversations()
  const {
    conversations,
    loading: listLoading,
    loadingMore,
    hasMore,
    error: listError,
    refresh,
    loadMore,
    create,
    remove,
    restore,
    rename,
  } = list
  const onExchange = useCallback(() => void refresh(), [refresh])
  const routedId = activeId !== null && Number.isFinite(activeId) ? activeId : null
  const thread = useConversation(routedId, onExchange)
  const {
    detail,
    loading,
    error,
    hasMore: threadHasMore,
    loadingOlder,
    loadOlder,
    pendingText,
    pendingSince,
    pendingUserLanded,
    send,
    stop,
    stopping,
  } = thread
  // Below the phone breakpoint the route swaps to the M07f tree: the rail
  // becomes a sheet behind a title row and the thread owns the viewport. Both
  // hooks live here so the two trees share one source of truth and switching
  // width mid-run keeps the pending turn.
  const mobile = useMobileViewport()

  const [draft, setDraft] = useState('')
  const [createError, setCreateError] = useState<string | null>(null)
  const [renamingId, setRenamingId] = useState<number | null>(null)
  const [renameError, setRenameError] = useState<string | null>(null)
  const threadEndRef = useRef<HTMLLIElement>(null)
  const sending = pendingText !== null

  // Voice-output toggle (fleet UX rule: voice in → voice out, typed in →
  // silent — this mutes even the voiced path). Client-owned: PCC has no
  // server-side user settings, and the flag only governs local playback.
  const [voiceOutput, setVoiceOutput] = useState(
    () => localStorage.getItem('agent-voice-output') !== 'off',
  )
  // Muting also cuts off a reply already being spoken (#366); the stop
  // settles it, so the hands-free loop's audioIdle() wait still ends.
  const toggleVoiceOutput = () => {
    if (voiceOutput) stopPlayback()
    setVoiceOutput((on) => {
      localStorage.setItem('agent-voice-output', on ? 'off' : 'on')
      return !on
    })
  }

  const [bargeIn, toggleBargeIn] = useBargeIn()

  // Voice-initiated turns speak the reply (typed turns never do). Playback
  // is started, not awaited — MicButton's hands-free loop waits on
  // audioIdle() so the mic still reopens only after the reply finishes.
  // localStorage (not the state) is read at speak time: hands-free VAD
  // callbacks close over this function from an earlier render, and the
  // stored flag is the always-current source of truth.
  //
  // `heard` (#561) is how much of the last spoken reply played before the user
  // talked over it, passed by MicButton only with barge-in on. It goes with
  // this one spoken message so the agent doesn't assume the rest was heard;
  // typed messages never carry one.
  const onTranscript = async (text: string, _interactionId?: string, heard?: Heard) => {
    const reply = await send(text, heard ? { heard } : undefined)
    if (reply && localStorage.getItem('agent-voice-output') !== 'off') {
      void playText(reply)
    }
  }

  // Keep the newest turn in view as messages/pending state arrive. Keyed on
  // the newest message id rather than the count, so prepending an older page
  // (#244) doesn't yank the user back to the bottom of the thread.
  // (Guarded call: jsdom has no scrollIntoView.)
  const newestMessageId = detail?.messages.at(-1)?.id
  useEffect(() => {
    threadEndRef.current?.scrollIntoView?.({ block: 'end' })
  }, [newestMessageId, pendingText])

  const openConversation = (id: number) => navigate(`/agent/${id}`)

  // Both "New conversation" buttons fire-and-forget this, and that helper's
  // contract is that the rejection is already surfaced — so it has to be
  // surfaced here (#219). Component state, not the hook's `error`: that one
  // belongs to the list load and is cleared by the next successful refresh
  // (an agent turn refreshes the sidebar), which would wipe this message out
  // from under the user — the same reasoning as the dependency-removal fix in
  // #220. A failed create navigates nowhere and stays retryable.
  const startConversation = async () => {
    setCreateError(null)
    try {
      const conversation = await create()
      openConversation(conversation.id)
    } catch (e: unknown) {
      setCreateError(apiErrorMessage(e, 'Could not start a new conversation'))
    }
  }

  // Delete acts immediately and offers five seconds of undo (a server
  // restore) instead of `window.confirm()` — the same hook the phone tree
  // uses (#327). Same contract as `startConversation` (#229): the button
  // fire-and-forgets it, so failures land in `deleteError`, which the list's
  // load-owned `error` can't wipe; a rejected delete navigates nowhere and the
  // row stays for a retry. Deleting the active conversation goes to `/agent`;
  // undoing it comes back.
  const { undo, deleteError, deleteConversation, undoDelete } =
    useConversationDelete(routedId, remove, restore)

  // Rename in place on the rail row (#327; the phone uses a sheet). Same
  // contract as delete: the failure lands in component state the list's own
  // load error can't wipe, and the field stays open for a retry (it rethrows
  // to tell the field so).
  const startRename = (id: number) => {
    setRenameError(null)
    setRenamingId(id)
  }
  const cancelRename = () => setRenamingId(null)
  const saveRename = async (id: number, title: string) => {
    setRenameError(null)
    try {
      await rename(id, title)
      setRenamingId(null)
    } catch (e: unknown) {
      setRenameError(apiErrorMessage(e, 'Could not rename the conversation'))
      throw e
    }
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    const content = draft.trim()
    if (content === '' || sending || activeId === null) return
    setDraft('')
    await send(content)
  }

  // Enter sends, Shift+Enter makes a newline (the form's onSubmit handles
  // the actual send so both paths stay identical).
  const onComposerKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault()
      event.currentTarget.form?.requestSubmit()
    }
  }

  // MobileAgent calls `useConversationDelete` itself; both instances read the
  // same external store, so a width switch mid-undo keeps the bar.
  if (mobile) return <MobileAgent activeId={routedId} list={list} thread={thread} />

  return (
    <main className="agent-page">
      <aside className="agent-sidebar" aria-label="Conversations">
        <button
          type="button"
          className="agent-new-chat"
          onClick={() => fireAndForget(startConversation())}
        >
          <MessageSquarePlus size={17} aria-hidden="true" />
          New conversation
        </button>

        {/* The sidebar is always mounted, so one alert covers both buttons. */}
        {createError && <p role="alert" className="error">{createError}</p>}
        {deleteError && <p role="alert" className="error">{deleteError}</p>}
        {renameError && <p role="alert" className="error">{renameError}</p>}
        {listError && <p role="alert" className="error">{listError}</p>}
        {listLoading && <div className="page-loading">Loading…</div>}
        {!listLoading && conversations.length === 0 && (
          <p className="agent-sidebar-empty">No conversations yet.</p>
        )}

        <ul className="agent-conversation-list">
          {conversations.map((conversation) => (
            <li key={conversation.id}>
              <div
                className={`agent-conversation${
                  conversation.id === activeId ? ' active' : ''
                }`}
              >
                {renamingId === conversation.id ? (
                  <div className="agent-conversation-edit">
                    <ConversationTitleField
                      conversation={conversation}
                      onSave={(title) => saveRename(conversation.id, title)}
                      onCancel={cancelRename}
                    />
                  </div>
                ) : (
                  <>
                    <button
                      type="button"
                      className="agent-conversation-open"
                      onClick={() => openConversation(conversation.id)}
                    >
                      <span className="agent-conversation-title">
                        {conversation.title ?? 'New conversation'}
                      </span>
                      <span className="agent-conversation-time">
                        {formatRelative(conversation.updated_at)}
                      </span>
                    </button>
                    {/* Editing owns the row; the actions return when it settles. */}
                    <button
                      type="button"
                      className="agent-conversation-action"
                      aria-label={`Rename conversation ${conversation.title ?? conversation.id}`}
                      title="Rename"
                      onClick={() => startRename(conversation.id)}
                    >
                      <Pencil size={14} aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      className="agent-conversation-action agent-conversation-delete"
                      aria-label={`Delete conversation ${conversation.title ?? conversation.id}`}
                      // The server rejects a delete during that conversation's
                      // run with 409 (#149); don't offer the action we know
                      // will fail.
                      disabled={sending && conversation.id === activeId}
                      title={
                        sending && conversation.id === activeId
                          ? 'The agent is working — you can delete this once it finishes'
                          : undefined
                      }
                      onClick={() => fireAndForget(deleteConversation(conversation))}
                    >
                      <Trash2 size={15} aria-hidden="true" />
                    </button>
                  </>
                )}
              </div>
            </li>
          ))}
        </ul>

        {/* The list is paged (#193): every older conversation stays reachable
            rather than falling off the end of the first page. */}
        {hasMore && (
          <button
            type="button"
            className="agent-load-more"
            onClick={() => fireAndForget(loadMore())}
            disabled={loadingMore}
          >
            {loadingMore ? 'Loading…' : 'Load older conversations'}
          </button>
        )}

        {/* Rail-scoped, sticky at its foot: next to the row that just left. */}
        {undo && (
          <ConversationUndoBar undo={undo} onUndo={undoDelete} className="agent-undo-bar" />
        )}
      </aside>

      <section className="agent-thread" aria-label="Agent chat">
        {activeId === null ? (
          <div className="agent-thread-empty">
            <GlitchMark size={28} />
            <h1>Agent</h1>
            <p>
              Ask for anything your projects need — “create a task…”, “what’s
              overdue?”, “plan my day”. Every change the agent makes is audited
              and undoable from the trash.
            </p>
            <button
              type="button"
              className="agent-new-chat"
              onClick={() => fireAndForget(startConversation())}
            >
              <MessageSquarePlus size={17} aria-hidden="true" />
              Start a conversation
            </button>
          </div>
        ) : (
          <>
            {error && <p role="alert" className="error">{error}</p>}
            {loading && <div className="page-loading">Loading conversation…</div>}

            <ul className="agent-messages">
              {/* The thread is paged (#244): a long conversation loads its
                  newest page, and every older turn stays reachable from here
                  instead of being serialized into one unbounded response. */}
              {threadHasMore && (
                <li className="agent-thread-load-older">
                  <button
                    type="button"
                    className="agent-load-more"
                    onClick={() => fireAndForget(loadOlder())}
                    disabled={loadingOlder}
                  >
                    {loadingOlder ? 'Loading…' : 'Load older messages'}
                  </button>
                </li>
              )}
              {detail?.messages.map((message) => (
                <MessageBubble key={message.id} message={message} />
              ))}
              {pendingText !== null && (
                <PendingExchange
                  text={pendingText}
                  onStop={() => fireAndForget(stop())}
                  stopping={stopping}
                  since={pendingSince}
                  hideUserBubble={pendingUserLanded}
                />
              )}
              {!loading &&
                detail?.messages.length === 0 &&
                pendingText === null && (
                  <li className="agent-thread-hint">
                    What should the agent do? It can read and change your
                    projects and tasks.
                  </li>
                )}
              {/* Autoscroll sentinel — must live INSIDE the scroll container
                  (the ul), or scrollIntoView can't scroll the thread. */}
              <li ref={threadEndRef} className="agent-thread-sentinel" aria-hidden="true" />
            </ul>

            <form className="agent-composer" onSubmit={(e) => void submit(e)}>
              <textarea
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                onKeyDown={onComposerKeyDown}
                placeholder={
                  sending
                    ? 'The agent is working…'
                    : 'Message the agent (Enter to send)'
                }
                aria-label="Message the agent"
                rows={2}
                disabled={sending}
              />
              {/* Hold the mic to flip spoken replies; a tap still talks. */}
              <MicHold className="agent-mic" muted={!voiceOutput} onHold={toggleVoiceOutput}>
                <MicButton onTranscript={onTranscript} disabled={sending} bargeIn={bargeIn} />
              </MicHold>
              <button
                type="button"
                className="agent-voice-toggle"
                onClick={toggleBargeIn}
                aria-pressed={bargeIn}
                aria-label="Talk over replies"
                title={
                  bargeIn
                    ? 'Talking over a spoken reply stops it'
                    : 'Spoken replies play to the end'
                }
              >
                {bargeIn ? (
                  <Ear size={17} aria-hidden="true" />
                ) : (
                  <EarOff size={17} aria-hidden="true" />
                )}
              </button>
              <button
                type="button"
                className="agent-voice-toggle"
                onClick={toggleVoiceOutput}
                aria-pressed={voiceOutput}
                aria-label={
                  voiceOutput ? 'Mute spoken replies' : 'Unmute spoken replies'
                }
                title={voiceOutput ? 'Spoken replies on' : 'Spoken replies off'}
              >
                {voiceOutput ? (
                  <Volume2 size={17} aria-hidden="true" />
                ) : (
                  <VolumeX size={17} aria-hidden="true" />
                )}
              </button>
              <button
                type="submit"
                className="btn--primary agent-send"
                disabled={sending || draft.trim() === ''}
                aria-label="Send message"
              >
                <SendHorizontal size={17} aria-hidden="true" />
              </button>
            </form>
          </>
        )}
      </section>
    </main>
  )
}
