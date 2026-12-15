import { platformRequest } from "./platformRequest";
import { loadSessionToken } from "./session";

export type StudentAiStatus = {
  enabled: boolean;
  code: string;
  reason: string | null;
  max_followup_turns: number;
  max_followup_chars: number;
  max_variants: number;
};

export type StudentAiExplanation = {
  answer: string;
  steps: string[];
  pitfall: string;
  missed_points: string[];
};

export type StudentAiFollowupTurn = { turn: number; question: string; answer: string };

export type StudentAiExplainResponse = {
  explanation: StudentAiExplanation;
  cached: boolean;
  followups: StudentAiFollowupTurn[];
  followup_remaining: number;
};

export type StudentAiFollowupResponse = {
  answer: string;
  turn: number;
  followups: StudentAiFollowupTurn[];
  followup_remaining: number;
};

export type StudentAiVariantCheck = {
  correct: boolean;
  student_answer: string;
  answer: string;
  explanation: string;
  feedback?: string;
};

export type StudentAiVariant = {
  variant_id: string;
  slot: number;
  remaining: number;
  practice_only: boolean;
  question: { type: string; content: string; options?: Record<string, string> | null };
  checked?: StudentAiVariantCheck;
};

export type StudentAiSummary = { lines: string[]; no_mistakes: boolean; cached: boolean };

export type MistakeRef = { attempt_id: string; question_id: string };

const STATUS_TTL_MS = 15_000;
let statusCache: { token: string; at: number; value: Promise<StudentAiStatus> } | null = null;
const statusListeners = new Set<() => void>();
const summaryCache = new Map<string, StudentAiSummary>();

function currentTokenKey(): string {
  return loadSessionToken() ?? "";
}

/** 学生 AI 可用状态（学校/平台开关、是否在答题中），按当前会话短时复用。 */
export function fetchStudentAiStatus(force = false): Promise<StudentAiStatus> {
  const now = Date.now();
  const token = currentTokenKey();
  if (!force && statusCache && statusCache.token === token && now - statusCache.at < STATUS_TTL_MS) {
    return statusCache.value;
  }
  const value = platformRequest<StudentAiStatus>("/api/student/ai/status").catch((error) => {
    if (statusCache?.value === value) statusCache = null;
    throw error;
  });
  statusCache = { token, at: now, value };
  return value;
}

export function subscribeStudentAiStatus(listener: () => void): () => void {
  statusListeners.add(listener);
  return () => {
    statusListeners.delete(listener);
  };
}

export function resetStudentAiStatusCache() {
  statusCache = null;
  summaryCache.clear();
  statusListeners.forEach((listener) => listener());
}

export function getCachedAiSummary(attemptId: string): StudentAiSummary | undefined {
  return summaryCache.get(`${currentTokenKey()}:${attemptId}`);
}

function post<T>(path: string, body: unknown): Promise<T> {
  return platformRequest<T>(path, { method: "POST", body: JSON.stringify(body) });
}

export const studentAi = {
  subscribeStatus: subscribeStudentAiStatus,
  getCachedSummary: getCachedAiSummary,
  explain: (ref: MistakeRef) => post<StudentAiExplainResponse>("/api/student/ai/explain", ref),
  followup: (ref: MistakeRef, message: string) => post<StudentAiFollowupResponse>("/api/student/ai/followup", { ...ref, message }),
  hint: (ref: MistakeRef) => post<{ hint: string }>("/api/student/ai/hint", ref),
  variant: (ref: MistakeRef, fresh = false) => post<StudentAiVariant>("/api/student/ai/variant", { ...ref, fresh }),
  checkVariant: (variantId: string, answer: string) =>
    post<StudentAiVariantCheck>("/api/student/ai/variant/check", { variant_id: variantId, answer }),
  summary: async (attemptId: string) => {
    const key = `${currentTokenKey()}:${attemptId}`;
    const hit = summaryCache.get(key);
    if (hit) return hit;
    const reply = await post<StudentAiSummary>("/api/student/ai/summary", { attempt_id: attemptId });
    summaryCache.set(key, reply);
    return reply;
  },
};
