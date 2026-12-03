import { useEffect, useLayoutEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import ReactMarkdown from 'react-markdown'
import { ChevronDown, MessageSquarePlus, MoreHorizontal, SendHorizontal } from 'lucide-react'
import { apiErrorMessage } from '../../../api/errorMessage'
import { GlitchMark } from '../../../components/GlitchMark'
import type { AgentMessage, Conversation } from '../../../types/agent'
import { fireAndForget } from '../../../utils/async'
import { formatRelative } from '../../../utils/dates'
import { MicButton } from '../../../voice/MicButton'
import { MicHold } from '../../../voice/MicHold'
import { useBargeIn } from '../../../hooks/useBargeIn'
import { playText, stopPlayback, type Heard } from '../../../voice/tts'
import { MARKDOWN_COMPONENTS, STOP_FALLBACK } from '../markdown'
import type { UseConversation } from '../useConversation'
import type { UseConversations } from '../useConversations'
import { ConversationUndoBar } from '../ConversationUndoBar'
import { useConversationDelete } from '../useConversationDelete'
import { ActionsSheet, ConversationsSheet, RenameSheet } from './AgentSheets'
import { LoadOlderButton } from './LoadOlderButton'
import { MobileTrajectory } from './MobileTrajectory'
import { formatElapsed, SLOW_RUN_AFTER_S, useElapsedSeconds } from '../useElapsedSeconds'

/* M07f — /agent at phone width.
 *
 * The thread owns the viewport. The rail leaves the route (it is a sheet
 * behind the 44px title row), the agent's reply gets the full column instead
 * of a 228px bubble, every read the loop made collapses into one row, and the
 * wait shows an elapsed clock (with Stop beside it, #324) instead of three
 * dots. Delete acts immediately
 * from a swipe or the ⋯ sheet and offers five seconds of undo, which is what
 * lets `window.confirm()` go.
 *
 * Divergences from the prototype, where its local state meets the service
 * layer:
 *
 *  - Undo is a server restore (`POST …/restore`), not a snapshot: the delete
 *    is the existing soft delete, so undo is audited and survives a reload.
 *    Undoing the active conversation navigates back to it and the thread
 *    refetches — there is no client-held copy of the messages to restore.
 *    The pending undo itself sits in `../deleteUndoStore`, outside this tree,
 *    because that navigation remounts the page (see the store).
 *  - Deleting from inside the conversations sheet closes the sheet. The sheet
 *    is a native modal `<dialog>`, whose top layer would sit over the undo bar
 *    and leave it inert for its whole five seconds.
 *  - The composer's mic slot shows the vendored `MicButton` whenever the draft
 *    is empty. Where the browser can't record it renders its own greyed mic,
 *    which says why on tap (#565); this page has no gate of its own. The hold
 *    still flips spoken replies there: playback needs no recording.
 */

const COMPOSER_MAX_HEIGHT_PX = 96
const VOICE_OUTPUT_KEY = 'agent-voice-output'
/** How long the "Spoken replies off/on" bar stays after a mic hold. */
const VOICE_NOTICE_MS = 2000

/** Where the actions chain was entered: a row of the conversations sheet, or
 * the title row's ⋯. Dismissing anything in the chain (#346) goes back to it. */
type SheetOrigin = 'conversations' | 'title'

type Sheet =
  /** `focusId`: the row to hand focus back to on returning from its actions. */
  | { kind: 'conversations'; focusId?: number }
  | { kind: 'actions'; target: Conversation; from: SheetOrigin }
  | { kind: 'rename'; target: Conversation; from: SheetOrigin }

interface Props {
  activeId: number | null
  list: UseConversations
  thread: UseConversation
}

export function MobileAgent({ activeId, list, thread }: Props) {
  const navigate = useNavigate()
  const { conversations, loading: listLoading, loadingMore, hasMore, error: listError, loadMore, create, remove, restore, rename } = list
  const { detail, loading, error, hasMore: threadHasMore, loadingOlder, loadOlder, pendingText, pendingSince, pendingUserLanded, send, stop, stopping } = thread
  const sending = pendingText !== null

  const [draft, setDraft] = useState('')
  const [sheet, setSheet] = useState<Sheet | null>(null)
  const { undo, deleteError, deleteConversation: removeWithUndo, undoDelete } = useConversationDelete(activeId, remove, restore)
  const [createError, setCreateError] = useState<string | null>(null)
  const [renameError, setRenameError] = useState<string | null>(null)
  const threadEndRef = useRef<HTMLLIElement>(null)
  const composerRef = useRef<HTMLTextAreaElement>(null)
  const elapsed = useElapsedSeconds(sending, pendingSince)

  // Device preference, same key and semantics as desktop (see AgentPage).
  const [voiceOutput, setVoiceOutput] = useState(
    () => localStorage.getItem(VOICE_OUTPUT_KEY) !== 'off',
  )
  // Muting also silences the reply already being spoken (#366) — both mute
  // paths (the mic hold and the ⋯ sheet switch) come through here. The stop
  // settles that playback, so a hands-free loop waiting on audioIdle() reopens
  // the mic rather than staying paused.
  const toggleVoiceOutput = () => {
    if (voiceOutput) stopPlayback()
    setVoiceOutput((on) => {
      localStorage.setItem(VOICE_OUTPUT_KEY, on ? 'off' : 'on')
      return !on
    })
  }

  const [bargeIn, toggleBargeIn] = useBargeIn()

  // Holding the mic flips the same preference (#326). The bar is a brief
  // visual echo; the always-mounted status region is what gets announced.
  const [voiceNotice, setVoiceNotice] = useState<string | null>(null)
  const voiceNoticeTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => () => { if (voiceNoticeTimer.current) clearTimeout(voiceNoticeTimer.current) }, [])
  const toggleVoiceByHold = () => {
    const next = !voiceOutput
    toggleVoiceOutput()
    setVoiceNotice(next ? 'Spoken replies on' : 'Spoken replies off')
    if (voiceNoticeTimer.current) clearTimeout(voiceNoticeTimer.current)
    voiceNoticeTimer.current = setTimeout(() => setVoiceNotice(null), VOICE_NOTICE_MS)
  }

  // Keep the newest turn in view. Keyed on the newest message id rather than
  // the count, so prepending an older page (#244) doesn't yank the user down.
  // (Guarded call: jsdom has no scrollIntoView.)
  const newestMessageId = detail?.messages.at(-1)?.id
  useEffect(() => {
    threadEndRef.current?.scrollIntoView?.({ block: 'end' })
  }, [newestMessageId, pendingText])

  // Prepending an older page keeps the reader where they were (#244, #325):
  // the tap records the distance from the thread's bottom, and once the page
  // lands (the oldest id changes) the same distance is restored before paint.
  // CSS scroll anchoring can't do this — the tap happens at scrollTop 0, where
  // Chromium doesn't anchor, and iOS Safari has no scroll anchoring at all.
  const threadRef = useRef<HTMLUListElement>(null)
  const olderFromBottom = useRef<number | null>(null)
  const oldestMessageId = detail?.messages[0]?.id
  useLayoutEffect(() => {
    const list = threadRef.current
    const fromBottom = olderFromBottom.current
    olderFromBottom.current = null
    if (list !== null && fromBottom !== null) list.scrollTop = list.scrollHeight - fromBottom
  }, [oldestMessageId])
  const loadOlderAnchored = () => {
    const list = threadRef.current
    if (list !== null) olderFromBottom.current = list.scrollHeight - list.scrollTop
    fireAndForget(loadOlder())
  }

  const active: Conversation | null =
    conversations.find((conversation) => conversation.id === activeId) ??
    (detail !== null && detail.id === activeId
      ? { id: detail.id, title: detail.title, created_at: detail.created_at, updated_at: detail.updated_at }
      : null)
  const title = active?.title ?? detail?.title ?? 'New conversation'

  const openConversation = (id: number) => {
    setSheet(null)
    navigate(`/agent/${id}`)
  }

  // Same contract as desktop (#219): `create` rejects are surfaced here, in
  // component state the list's own error cannot wipe out.
  const startConversation = async () => {
    setSheet(null)
    setCreateError(null)
    try {
      const conversation = await create()
      navigate(`/agent/${conversation.id}`)
    } catch (e: unknown) {
      setCreateError(apiErrorMessage(e, 'Could not start a new conversation'))
    }
  }

  /** Delete now, offer five seconds to take it back (shared with desktop —
   * see `useConversationDelete`). */
  const deleteConversation = (target: Conversation) => {
    setSheet(null)
    return removeWithUndo(target)
  }

  /** Dismissing row actions or their Rename (Escape, Cancel, handle, scrim)
   * goes back to where the chain started: the conversations sheet, focused on
   * that row, or — from the title row's ⋯ — nothing (#346). Completing an
   * action (Delete, Rename save) still closes everything. */
  const dismissTo = (from: SheetOrigin, target: Conversation) => {
    setSheet(from === 'conversations' ? { kind: 'conversations', focusId: target.id } : null)
  }

  const saveTitle = async (target: Conversation, nextTitle: string) => {
    setRenameError(null)
    try {
      await rename(target.id, nextTitle)
      setSheet(null)
    } catch (e: unknown) {
      setRenameError(apiErrorMessage(e, 'Could not rename the conversation'))
    }
  }

  // Voice-initiated turns speak the reply; typed turns never do. localStorage
  // is read at speak time because hands-free callbacks close over an earlier
  // render (see AgentPage for the full reasoning).
  // `heard` (#561) rides the spoken message only: how much of the last reply
  // played before the user talked over it (see AgentPage).
  const onTranscript = async (text: string, _interactionId?: string, heard?: Heard) => {
    const reply = await send(text, heard ? { heard } : undefined)
    if (reply && localStorage.getItem(VOICE_OUTPUT_KEY) !== 'off') {
      void playText(reply)
    }
  }

  const resizeComposer = (element: HTMLTextAreaElement) => {
    element.style.height = 'auto'
    element.style.height = `${Math.min(element.scrollHeight, COMPOSER_MAX_HEIGHT_PX)}px`
  }

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    const content = draft.trim()
    if (content === '' || sending || activeId === null) return
    setDraft('')
    if (composerRef.current) composerRef.current.style.height = ''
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

  const draftEmpty = draft.trim() === ''
  const listErrors = [createError, deleteError, listError].filter((m): m is string => m !== null)

  return (
    <main className="agent-page mobile-agent">
      {activeId === null ? (
        <div className="magent-empty">
          <GlitchMark size={34} />
          <h1>Agent</h1>
          <p>
            Ask for anything your projects need — “create a task…”, “what’s
            overdue?”, “plan my day”. Every change the agent makes is audited
            and undoable from the trash.
          </p>
          {listErrors.map((message) => (
            <p key={message} role="alert" className="error">
              {message}
            </p>
          ))}
          <button type="button" className="magent-empty-start" onClick={() => fireAndForget(startConversation())}>
            <MessageSquarePlus size={17} aria-hidden="true" />
            Start a conversation
          </button>
          {conversations.length > 0 && (
            <button type="button" className="magent-empty-recents" onClick={() => setSheet({ kind: 'conversations' })}>
              {conversations.length} recent {conversations.length === 1 ? 'conversation' : 'conversations'}
            </button>
          )}
        </div>
      ) : (
        <>
          <div className="magent-title-row">
            <button
              type="button"
              className="magent-title"
              aria-label="Switch conversation"
              aria-haspopup="dialog"
              onClick={() => setSheet({ kind: 'conversations' })}
            >
              <span>{title}</span>
              <ChevronDown size={15} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="magent-more"
              aria-label="Conversation actions"
              aria-haspopup="dialog"
              disabled={active === null}
              onClick={() => active && setSheet({ kind: 'actions', target: active, from: 'title' })}
            >
              <MoreHorizontal size={18} aria-hidden="true" />
            </button>
          </div>

          {listErrors.map((message) => (
            <p key={message} role="alert" className="error magent-error">
              {message}
            </p>
          ))}
          {error && <p role="alert" className="error magent-error">{error}</p>}

          <ul ref={threadRef} className="magent-thread" aria-label="Agent chat">
            {loading && <li className="magent-thread-note">Loading conversation…</li>}
            {threadHasMore && (
              <li className="magent-thread-older">
                <LoadOlderButton
                  label="Load older messages"
                  loading={loadingOlder}
                  direction="up"
                  onLoad={loadOlderAnchored}
                />
              </li>
            )}
            {detail?.messages.map((message) =>
              message.role === 'user' ? (
                <UserTurn key={message.id} message={message} />
              ) : (
                <AgentTurn key={message.id} message={message} />
              ),
            )}
            {pendingText !== null && (
              <>
                {/* After a remount mid-run the fetched thread already holds
                    this turn (#353); don't repeat it. */}
                {!pendingUserLanded && (
                  <li className="magent-turn magent-turn--user">
                    <div className="magent-bubble">{pendingText}</div>
                  </li>
                )}
                <li className="magent-turn magent-turn--agent">
                  <div className="magent-label">
                    <GlitchMark size={18} />
                    <span>Agent</span>
                  </div>
                  <div className="magent-working" role="status">
                    <div>
                      <span className="magent-working-line">
                        {stopping ? 'Stopping — finishing the current step' : 'Working — reading your projects'}
                      </span>
                      {elapsed >= SLOW_RUN_AFTER_S && !stopping && (
                        <span className="magent-working-sub">First run today can take a minute</span>
                      )}
                    </div>
                    <span className="magent-clock">{formatElapsed(elapsed)}</span>
                    {/* Stops at the next model/tool boundary; the turn that
                        lands says what ran (#324). */}
                    <button
                      type="button"
                      className="magent-stop"
                      onClick={() => fireAndForget(stop())}
                      disabled={stopping}
                    >
                      {stopping ? 'Stopping…' : 'Stop'}
                    </button>
                  </div>
                </li>
              </>
            )}
            {!loading && detail?.messages.length === 0 && pendingText === null && (
              <li className="magent-thread-note">
                What should the agent do? It can read and change your projects and tasks.
              </li>
            )}
            {/* Autoscroll sentinel — inside the scroll container, or
                scrollIntoView can't scroll the thread. */}
            <li ref={threadEndRef} className="magent-thread-sentinel" aria-hidden="true" />
          </ul>

          <form className="magent-composer" onSubmit={(e) => void submit(e)}>
            <textarea
              ref={composerRef}
              value={draft}
              rows={1}
              onChange={(e) => {
                setDraft(e.target.value)
                resizeComposer(e.target)
              }}
              onKeyDown={onComposerKeyDown}
              placeholder={sending ? 'The agent is working…' : 'Message the agent…'}
              aria-label="Message the agent"
              disabled={sending}
            />
            {draftEmpty ? (
              <MicHold className="magent-mic" onHold={toggleVoiceByHold} muted={!voiceOutput}>
                <MicButton onTranscript={onTranscript} disabled={sending} bargeIn={bargeIn} />
              </MicHold>
            ) : (
              <button
                type="submit"
                className="magent-send"
                disabled={sending || draftEmpty}
                aria-label="Send message"
              >
                <SendHorizontal size={19} aria-hidden="true" />
              </button>
            )}
          </form>
        </>
      )}

      {undo && <ConversationUndoBar undo={undo} onUndo={undoDelete} className="magent-undo-bar" />}
      {voiceNotice !== null && !undo && (
        <div className="magent-undo-bar magent-voice-note" aria-hidden="true">
          <span>{voiceNotice}</span>
        </div>
      )}
      {/* Mounted ahead of any hold (the mic is always there) so the first
          announcement is not lost to a freshly inserted live region. */}
      <p className="visually-hidden" role="status" aria-live="polite">
        {voiceNotice ?? ''}
      </p>

      {sheet?.kind === 'conversations' && (
        <ConversationsSheet
          conversations={conversations}
          activeId={activeId}
          loading={listLoading}
          loadingMore={loadingMore}
          hasMore={hasMore}
          busyId={sending ? activeId : null}
          errors={listErrors}
          onOpen={openConversation}
          onNew={() => fireAndForget(startConversation())}
          onLoadMore={() => fireAndForget(loadMore())}
          onDelete={(target) => fireAndForget(deleteConversation(target))}
          focusId={sheet.focusId ?? null}
          onActions={(target) => setSheet({ kind: 'actions', target, from: 'conversations' })}
          onClose={() => setSheet(null)}
        />
      )}

      {sheet?.kind === 'actions' && (
        <ActionsSheet
          target={sheet.target}
          busy={sending && sheet.target.id === activeId}
          voiceOutput={voiceOutput}
          onRename={() => {
            setRenameError(null)
            setSheet({ kind: 'rename', target: sheet.target, from: sheet.from })
          }}
          onToggleVoice={toggleVoiceOutput}
          bargeIn={bargeIn}
          onToggleBargeIn={toggleBargeIn}
          onDelete={() => fireAndForget(deleteConversation(sheet.target))}
          onClose={() => dismissTo(sheet.from, sheet.target)}
        />
      )}

      {sheet?.kind === 'rename' && (
        <RenameSheet
          target={sheet.target}
          error={renameError}
          onSave={(nextTitle) => fireAndForget(saveTitle(sheet.target, nextTitle))}
          onClose={() => dismissTo(sheet.from, sheet.target)}
        />
      )}
    </main>
  )
}

function UserTurn({ message }: { message: AgentMessage }) {
  return (
    <li className="magent-turn magent-turn--user">
      <div className="magent-bubble">{message.content}</div>
      <span className="magent-time">{formatRelative(message.created_at)}</span>
    </li>
  )
}

/** The agent's reply is not a bubble: label line, trajectory, then the body
 * across the full column. One speaker gets a bubble, and it isn't the page. */
function AgentTurn({ message }: { message: AgentMessage }) {
  const stopReason = message.stop_reason
  return (
    <li className="magent-turn magent-turn--agent">
      <div className="magent-label">
        <GlitchMark size={18} />
        <span>Agent · {formatRelative(message.created_at)}</span>
      </div>
      {message.tool_calls !== null && message.tool_calls.length > 0 && (
        <MobileTrajectory messageId={message.id} records={message.tool_calls} />
      )}
      {message.content !== null && (
        <div className="magent-body">
          <ReactMarkdown components={MARKDOWN_COMPONENTS}>{message.content}</ReactMarkdown>
        </div>
      )}
      {stopReason !== null && stopReason !== 'completed' && (
        <p className="magent-stop-note" role="status">
          {STOP_FALLBACK[stopReason]}
        </p>
      )}
    </li>
  )
}
