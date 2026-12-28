/**
 * Rich event types for conversations
 *
 * These event types mirror the Python SDK's event system, providing
 * structured events for all conversation activities.
 */

import type {
  AcpToolCallEvent as AgentServerAcpToolCallEvent,
  ActionEvent as AgentServerActionEvent,
  AgentErrorEvent as AgentServerAgentErrorEvent,
  Condensation as AgentServerCondensationEvent,
  CondensationRequest as AgentServerCondensationRequestEvent,
  CondensationSummaryEvent as AgentServerCondensationSummaryEvent,
  ConversationErrorEvent as AgentServerConversationErrorEvent,
  ConversationStateUpdateEvent as AgentServerConversationStateUpdateEvent,
  ErrorClassification as AgentServerErrorClassification,
  Event as AgentServerEvent,
  HookExecutionEvent as AgentServerHookExecutionEvent,
  ImageContent as AgentServerImageContent,
  LlmCompletionLogEvent as AgentServerLlmCompletionLogEvent,
  MessageEvent as AgentServerMessageEvent,
  MessageToolCall as AgentServerMessageToolCall,
  ObservationEvent as AgentServerObservationEvent,
  ObservationPrunedEvent as AgentServerObservationPrunedEvent,
  PauseEvent as AgentServerPauseEvent,
  SecurityRisk as AgentServerSecurityRisk,
  StreamingDeltaEvent as AgentServerStreamingDeltaEvent,
  SystemPromptEvent as AgentServerSystemPromptEvent,
  TextContent as AgentServerTextContent,
  TokenEvent as AgentServerTokenEvent,
  ToolDefinition as AgentServerToolDefinition,
  UserRejectObservation as AgentServerUserRejectObservation,
} from '../generated/agent-server-schema';

export type ACPToolCallEvent = AgentServerAcpToolCallEvent;
export type ACPToolCallStatus = NonNullable<ACPToolCallEvent['status']>;
export type ACPToolKind = NonNullable<ACPToolCallEvent['tool_kind']>;
/**
 * The local conversation implementation represents tool inputs as opaque JSON.
 * Keep that client-side convenience while sourcing every other ActionEvent field
 * from the Agent Server schema.
 */
export type ActionEvent = Omit<
  AgentServerActionEvent,
  'action' | 'llm_response_id' | 'thought' | 'tool_call'
> & {
  action: Record<string, unknown> | null;
  llm_response_id?: EventID;
  thought?: AgentServerActionEvent['thought'] | string;
  tool_call?: AgentServerMessageToolCall;
};
export type AgentErrorEvent = AgentServerAgentErrorEvent;
export type CondensationEvent = AgentServerCondensationEvent;
export type CondensationRequestEvent = AgentServerCondensationRequestEvent;
export type CondensationSummaryEvent = AgentServerCondensationSummaryEvent;
export type ConversationErrorEvent = Omit<AgentServerConversationErrorEvent, 'source'> & {
  source?: EventSource;
};
export type ConversationStateUpdateEvent = AgentServerConversationStateUpdateEvent;
export type ErrorClassification = AgentServerErrorClassification;
export type HookExecutionEvent = AgentServerHookExecutionEvent;
export type HookExecutionEventType = NonNullable<HookExecutionEvent['hook_event_type']>;
export type LLMCompletionLogEvent = AgentServerLlmCompletionLogEvent;
export type MessageEvent = AgentServerMessageEvent;
export type MessageToolCall = AgentServerMessageToolCall;
/** Local conversations expose tool observations as opaque JSON values. */
export type ObservationEvent = Omit<AgentServerObservationEvent, 'observation'> & {
  observation: unknown;
};
export type ObservationPrunedEvent = AgentServerObservationPrunedEvent;
export type PauseEvent = AgentServerPauseEvent;
export type SecurityRisk = AgentServerSecurityRisk;
export type StreamingDeltaEvent = AgentServerStreamingDeltaEvent;
export type SystemPromptEvent = AgentServerSystemPromptEvent;
export type TokenEvent = AgentServerTokenEvent;
export type ToolDefinition = AgentServerToolDefinition;
export type UserRejectObservation = AgentServerUserRejectObservation;

/**
 * Event ID type - unique identifier for events
 */
export type EventID = string;

/**
 * Source of an event
 */
export type EventSource = 'agent' | 'user' | 'environment' | 'system' | 'hook';

/**
 * Base interface for all rich conversation events.
 * Extends the minimal Event interface from types/base.ts.
 */
export interface BaseEvent {
  /** Unique event identifier */
  id?: EventID;
  /** Event type/kind discriminator */
  kind: string;
  /** ISO timestamp when event was created */
  timestamp?: string;
  /** Source of the event */
  source?: EventSource;
  parent_id?: EventID | null;
}

/**
 * Confirmation request event - action waiting for user confirmation
 */
export interface ConfirmationRequestEvent extends BaseEvent {
  kind: 'ConfirmationRequestEvent';
  /** ID of the action awaiting confirmation */
  action_id: string;
  /** The action details */
  action: ActionEvent;
  /** Risk level of the action */
  risk_level?: 'low' | 'medium' | 'high' | 'unknown';
  /** Risk assessment details */
  risk_assessment?: string;
}

/**
 * Confirmation response event - user response to confirmation request
 */
export interface ConfirmationResponseEvent extends BaseEvent {
  kind: 'ConfirmationResponseEvent';
  /** ID of the action being responded to */
  action_id: string;
  /** Whether the action was accepted */
  accepted: boolean;
  /** User's reason for the decision */
  reason?: string;
}

/**
 * Stuck detection event - agent detected as stuck
 */
export interface StuckDetectionEvent extends BaseEvent {
  kind: 'StuckDetectionEvent';
  /** Type of stuck pattern detected */
  pattern:
    | 'action_observation_loop'
    | 'action_error_loop'
    | 'monologue'
    | 'alternating_pattern'
    | 'context_window_error';
  /** Number of repetitions detected */
  repetitions: number;
  /** Description of the stuck state */
  description: string;
}

/**
 * Finish event - agent finished the task
 */
export interface FinishEvent extends BaseEvent {
  kind: 'FinishEvent';
  /** Final message from the agent */
  message: string;
  /** Whether the task was completed successfully */
  success?: boolean;
}

/**
 * Think event - agent's internal reasoning
 */
export interface ThinkEvent extends BaseEvent {
  kind: 'ThinkEvent';
  /** The thought content */
  thought: string;
}

/** Emoji shortcodes a reaction can use. */
export type ReactionEmoji = 'eyes' | '+1' | 'white_check_mark' | 'tada' | 'thinking_face' | 'heart';

/**
 * Reaction event - an emoji put on (or taken off) a message.
 *
 * The latest event for a (target, emoji, source) triple is the current state.
 * The agent sees the user's reactions on its next turn, as one line with the
 * end of the message (`target_text_ending`); its own stay out of what it sees.
 */
export interface ReactionEvent extends BaseEvent {
  kind: 'ReactionEvent';
  /** The message or finish action the reaction is on */
  target_event_id: EventID;
  emoji: ReactionEmoji;
  /** True when this event takes the reaction off */
  removed: boolean;
  /** Who reacted: the agent or the user */
  source: 'agent' | 'user';
  /** The end of the reacted message's text (at most 500 characters), on the user's reactions */
  target_text_ending?: string | null;
  /** True when the message is longer than `target_text_ending` */
  target_text_clipped?: boolean;
}

/** The `openhands.tools.ask_user` tool's question payload. */
export interface AskUserAction {
  kind: 'AskUserAction' | 'AskUserForConversationAction';
  question: string;
  options: { label: string; consequence?: string }[];
  recommended?: number | null;
  for_conversation?: string | null;
}

/** The tool result acknowledges display; the answer arrives separately. */
export interface AskUserObservation {
  kind: 'AskUserObservation';
  content: (AgentServerTextContent | AgentServerImageContent)[];
  is_error: boolean;
}

/** A value in a filled form: text, a number, true/false, or picked labels. */
export type UserInputAnswerValue = string | number | boolean | string[];

/**
 * The user's answer to a request for their input, in MCP elicitation's
 * shape. Only an `accept` carries `content`, keyed by the form's fields; for
 * an `ask_user` question those are `choice` (the picked option's label) and
 * `words` (the user's own words). `decline` means the user skipped it.
 */
export interface UserInputAnswer {
  action: 'accept' | 'decline' | 'cancel';
  content?: Record<string, UserInputAnswerValue> | null;
}

/**
 * The user answered a pending request for their input on its card.
 *
 * For an `ask_user` question, `request_id` is the agent's `ask_user`
 * ActionEvent. The request stays pending until a genuine user MessageEvent
 * (source='user', no sender) follows it; an ordinary chat reply counts too.
 * This event alone does not close it: a crash before its following user
 * message is saved leaves it retryable. The agent reads that message, not
 * this event. Needs the `ask_user` feature.
 */
export interface UserInputAnswerEvent extends BaseEvent {
  kind: 'UserInputAnswerEvent';
  source: 'user';
  /** The request answered */
  request_id: EventID;
  answer: UserInputAnswer;
}

/**
 * An answer to an `ask_user` question saved by agent servers v1.64 to v1.71.
 * Nothing writes it now; older conversations can still hold one.
 */
export interface AskUserAnswerEvent extends BaseEvent {
  kind: 'AskUserAnswerEvent';
  source: 'user';
  /** The `ask_user` ActionEvent answered */
  ask_id: EventID;
  /** The option picked, counted from 0 */
  option_index?: number | null;
  /** The picked option's label, as it was shown */
  option_label?: string | null;
  /** The user's own words, when they added any */
  text?: string | null;
}

/**
 * Confirmation decision event - a caller's explicit approval or rejection of
 * the tool calls that were waiting for confirmation.
 *
 * Informational history: it names exactly the calls the decision covered and
 * says what the caller allowed, not what ran. Each call's `ObservationEvent`,
 * `AgentErrorEvent` or `UserRejectObservation` (which carries a rejection's
 * reason) shows what happened to it; an approved call may never run, for
 * example when the run is stopped first. The LLM does not see this event.
 */
export interface ConfirmationDecisionEvent extends BaseEvent {
  kind: 'ConfirmationDecisionEvent';
  source: 'user';
  decision: 'approved' | 'rejected';
  /** The ActionEvent ids the decision covered, in order; not proof they ran */
  action_ids: EventID[];
}

/**
 * Message edit event - the agent's edit of one of its earlier messages.
 *
 * The event log is append-only: the message itself never changes. Show the
 * latest edit's `text` in place of the message's text, marked as edited.
 * The LLM does not see this event. Needs the `message_edits` feature.
 */
export interface MessageEditEvent extends BaseEvent {
  kind: 'MessageEditEvent';
  /** The agent's message or finish action that was edited */
  target_event_id: EventID;
  /** The message's whole text after the edit */
  text: string;
  source: 'agent';
}

/**
 * Union type of all conversation events
 */
export type ConversationEvent =
  | AgentServerEvent
  | ObservationPrunedEvent
  | ReactionEvent
  | UserInputAnswerEvent
  | AskUserAnswerEvent
  | ConfirmationDecisionEvent
  | MessageEditEvent
  | ConfirmationRequestEvent
  | ConfirmationResponseEvent
  | StuckDetectionEvent
  | FinishEvent
  | ThinkEvent;

/**
 * Type guard to check if an event is a MessageEvent
 */
export function isMessageEvent(event: BaseEvent): event is MessageEvent {
  return event.kind === 'MessageEvent';
}

/**
 * Type guard to check if an event is a ReactionEvent
 */
export function isReactionEvent(event: BaseEvent): event is ReactionEvent {
  return event.kind === 'ReactionEvent';
}

/**
 * Type guard to check if an event is a UserInputAnswerEvent
 */
export function isUserInputAnswerEvent(event: BaseEvent): event is UserInputAnswerEvent {
  return event.kind === 'UserInputAnswerEvent';
}

/**
 * Type guard for the answer event older servers saved (see AskUserAnswerEvent)
 */
export function isAskUserAnswerEvent(event: BaseEvent): event is AskUserAnswerEvent {
  return event.kind === 'AskUserAnswerEvent';
}

/**
 * Type guard to check if an event is a ConfirmationDecisionEvent
 */
export function isConfirmationDecisionEvent(event: BaseEvent): event is ConfirmationDecisionEvent {
  return event.kind === 'ConfirmationDecisionEvent';
}

/**
 * Type guard to check if an event is a MessageEditEvent
 */
export function isMessageEditEvent(event: BaseEvent): event is MessageEditEvent {
  return event.kind === 'MessageEditEvent';
}

/**
 * Type guard to check if an event is an ActionEvent
 */
export function isActionEvent(event: BaseEvent): event is ActionEvent {
  return event.kind === 'ActionEvent';
}

/**
 * Type guard to check if an event is an ObservationEvent
 */
export function isObservationEvent(event: BaseEvent): event is ObservationEvent {
  return event.kind === 'ObservationEvent';
}

/**
 * Type guard to check if an event is an AgentErrorEvent
 */
export function isAgentErrorEvent(event: BaseEvent): event is AgentErrorEvent {
  return event.kind === 'AgentErrorEvent';
}

/**
 * Type guard to check if event is observation-like (has action_id)
 */
export function isObservationLike(
  event: BaseEvent
): event is ObservationEvent | AgentErrorEvent | UserRejectObservation {
  return (
    event.kind === 'ObservationEvent' ||
    event.kind === 'AgentErrorEvent' ||
    event.kind === 'UserRejectObservation'
  );
}

/**
 * Type guard to check if an event is a ConversationErrorEvent
 */
export function isConversationErrorEvent(event: BaseEvent): event is ConversationErrorEvent {
  return event.kind === 'ConversationErrorEvent';
}

export function isObservationPrunedEvent(event: BaseEvent): event is ObservationPrunedEvent {
  return event.kind === 'ObservationPrunedEvent';
}

/**
 * Type guard to check if an event is a CondensationEvent
 */
export function isCondensationEvent(event: BaseEvent): event is CondensationEvent {
  return event.kind === 'Condensation';
}

/**
 * Type guard to check if an event is a HookExecutionEvent
 */
export function isHookExecutionEvent(event: BaseEvent): event is HookExecutionEvent {
  return event.kind === 'HookExecutionEvent';
}

/**
 * Generate a unique event ID
 */
export function generateEventId(): EventID {
  return `evt_${Date.now()}_${crypto.randomUUID().substring(0, 8)}`;
}

/**
 * Create a base event with common fields
 */
export function createBaseEvent(kind: string, source?: EventSource): BaseEvent {
  return {
    id: generateEventId(),
    kind,
    timestamp: new Date().toISOString(),
    source,
  };
}
