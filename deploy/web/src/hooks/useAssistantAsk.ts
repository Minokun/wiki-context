import { useCallback, useEffect, useRef, useState } from "react";
import { streamAssistantAsk } from "../api/client";
import type { AssistantCitation, AssistantTurn } from "../types";

export interface UseAssistantAskOptions {
  vaultId: string;
  perspective: string;
  onEvidence: (resp: Record<string, unknown>) => void;
  onFinish?: () => void;
}

export function useAssistantAsk({
  vaultId,
  perspective,
  onEvidence,
  onFinish,
}: UseAssistantAskOptions) {
  const [turns, setTurns] = useState<AssistantTurn[]>([]);
  const [streaming, setStreaming] = useState(false);

  const abortRef = useRef<AbortController | null>(null);
  const requestSeqRef = useRef(0);
  const turnsRef = useRef<AssistantTurn[]>([]);
  turnsRef.current = turns;

  const stop = useCallback(() => {
    requestSeqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    setStreaming(false);
    setTurns((prev) =>
      prev.map((t) => (t.streaming ? { ...t, streaming: false, thinking: false } : t)),
    );
  }, []);

  const reset = useCallback(() => {
    requestSeqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    setStreaming(false);
    setTurns([]);
  }, []);

  // Clear history & cancel in-flight stream when vault or perspective changes
  useEffect(() => {
    requestSeqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    setStreaming(false);
    setTurns([]);
  }, [vaultId, perspective]);

  // Abort any in-flight stream on component unmount
  useEffect(() => {
    return () => {
      requestSeqRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, []);

  const ask = useCallback(
    async (
      rawQuestion: string,
      principalSpec: { type: "admin" | "group" | "token"; groups?: string[]; token_id?: string },
      options?: { isFollowUp?: boolean },
    ) => {
      const q = rawQuestion.trim();
      if (!vaultId || !q) return;

      requestSeqRef.current += 1;
      const mySeq = requestSeqRef.current;
      abortRef.current?.abort();
      const ctrl = new AbortController();
      abortRef.current = ctrl;

      const baseTurns = options?.isFollowUp ? turnsRef.current : [];
      const history = baseTurns
        .filter((t) => !t.error && t.answer.trim().length > 0)
        .slice(-3)
        .map((t) => ({ q: t.question, a: t.answer.slice(0, 600) }));

      const turnId = `${Date.now()}-${mySeq}`;
      const newTurn: AssistantTurn = {
        id: turnId,
        question: q,
        answer: "",
        citations: [],
        streaming: true,
        thinking: false,
      };

      setTurns(options?.isFollowUp ? [...baseTurns, newTurn] : [newTurn]);
      setStreaming(true);

      let receivedDoneOrError = false;
      try {
        await streamAssistantAsk(
          {
            vault_id: vaultId,
            question: q,
            principal_spec: principalSpec,
            history,
          },
          {
            onEvidence: (resp) => {
              if (requestSeqRef.current !== mySeq) return;
              const cites = (resp.citations || []) as AssistantCitation[];
              onEvidence(resp);
              setTurns((prev) =>
                prev.map((t) => (t.id === turnId ? { ...t, citations: cites } : t)),
              );
            },
            onThinking: (val) => {
              if (requestSeqRef.current !== mySeq) return;
              setTurns((prev) =>
                prev.map((t) => (t.id === turnId ? { ...t, thinking: val } : t)),
              );
            },
            onDelta: (chunk) => {
              if (requestSeqRef.current !== mySeq) return;
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === turnId
                    ? { ...t, thinking: false, answer: t.answer + chunk }
                    : t,
                ),
              );
            },
            onDone: (meta) => {
              if (requestSeqRef.current !== mySeq) return;
              receivedDoneOrError = true;
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === turnId
                    ? { ...t, streaming: false, thinking: false, meta }
                    : t,
                ),
              );
            },
            onError: (msg) => {
              if (requestSeqRef.current !== mySeq) return;
              receivedDoneOrError = true;
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === turnId
                    ? { ...t, streaming: false, thinking: false, error: msg }
                    : t,
                ),
              );
            },
          },
          ctrl.signal,
        );
      } catch (err) {
        if (requestSeqRef.current !== mySeq) return;
        const isAbort =
          ctrl.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError");
        if (!isAbort && !receivedDoneOrError) {
          const msg = err instanceof Error ? err.message : String(err);
          setTurns((prev) =>
            prev.map((t) =>
              t.id === turnId ? { ...t, streaming: false, thinking: false, error: msg } : t,
            ),
          );
        }
      } finally {
        if (requestSeqRef.current === mySeq) {
          setStreaming(false);
          setTurns((prev) =>
            prev.map((t) =>
              t.id === turnId && t.streaming
                ? { ...t, streaming: false, thinking: false }
                : t,
            ),
          );
          onFinish?.();
        }
      }
    },
    [vaultId, onEvidence, onFinish],
  );

  return {
    turns,
    streaming,
    ask,
    stop,
    reset,
  };
}
