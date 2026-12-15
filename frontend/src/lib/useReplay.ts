// Plays a recorded session back through the real UI
// (claude/replay-demo-plan.md).
//
// Steve is invite-only, so the people most likely to want to see it work
// are exactly the people who cannot log in. A screen recording was the
// obvious answer and the wrong one: it goes stale the moment the UI
// moves, and it proves nothing that a video editor could not have faked.
// This plays a real session -- exported from the `events` table, every
// tool call and error and recovery in the order it actually happened --
// through the same components a live session renders in.
//
// The transport is a clock and an array; everything downstream of
// `apply` is `useLiveSessionState`, shared verbatim with the live SSE
// path. That sharing is the point: if the chat UI changes, the replay
// changes with it, which is the failure mode a video has and this does
// not.
import { useCallback, useEffect, useRef, useState } from "react";
import { stripPlanMarker } from "./plan";
import { useLiveSessionState } from "./useLiveSessionState";
import type { SessionEvent } from "../types";

export interface ReplayMeta {
  title: string;
  repo: string;
  branch: string;
  recordedOn: string;
  realDurationSeconds: number;
  replayDurationSeconds: number;
  sourceEventCount: number;
}

// A recorded entry is either a live event to hand to the reducer, or the
// user's own turn. The latter has no `SessionEvent` variant because in a
// live session the browser already knows what it just sent -- `send()`
// appends it optimistically and the stream never echoes it back. A
// replay has no such sender, so the recording carries it explicitly.
type ReplayEntry =
  | { t: number; kind: "event"; event: SessionEvent }
  | { t: number; kind: "user"; text: string; approved: boolean };

interface ReplayDocument {
  meta: ReplayMeta;
  entries: ReplayEntry[];
}

// How often the clock advances while playing. 60ms is well under the
// threshold where the eye reads output as "arriving" rather than
// stepping, and coarse enough that a 750-entry timeline costs a
// negligible number of renders.
const TICK_MS = 60;

const noop = () => {};

export function useReplay(source: string) {
  const live = useLiveSessionState({ onSessionUpdate: noop, onStatusChange: noop });
  const { apply, resetStreamState, appendUserMessage, setHistory, setPlanMode } = live;

  const [meta, setMeta] = useState<ReplayMeta | null>(null);
  const [entries, setEntries] = useState<ReplayEntry[]>([]);
  const [loadFailed, setLoadFailed] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);
  const [positionMs, setPositionMs] = useState(0);

  // The index of the next entry not yet applied. Kept in a ref rather
  // than state because the tick below both reads and writes it many
  // times per second, and nothing renders off it directly.
  const cursor = useRef(0);

  const durationMs = entries.length ? entries[entries.length - 1].t : 0;

  const applyEntry = useCallback(
    (entry: ReplayEntry) => {
      if (entry.kind === "user") {
        // The approval marker is plumbing the live transcript hides too
        // -- see plan.ts. Stripping it here keeps that rule in one place
        // rather than baking a cleaned string into the recording.
        appendUserMessage(stripPlanMarker(entry.text));
      } else {
        apply(entry.event);
      }
    },
    [apply, appendUserMessage],
  );

  useEffect(() => {
    let cancelled = false;
    fetch(source)
      .then((response) => {
        if (!response.ok) throw new Error(String(response.status));
        return response.json() as Promise<ReplayDocument>;
      })
      .then((document) => {
        if (cancelled) return;
        setMeta(document.meta);
        setEntries(document.entries);
        // The recorded session ran in plan mode; the Plan tab only
        // renders its phase chrome when it knows that.
        setPlanMode(true);
      })
      .catch(() => {
        if (!cancelled) setLoadFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [source, setPlanMode]);

  // Rewind to zero and fast-forward to `targetMs` with no delays, so a
  // scrub lands in exactly the state playing there would have produced.
  // Replaying from the start rather than trying to *undo* events is what
  // keeps this honest: the reducer has no inverse (a `text_delta` that
  // appended cannot be un-appended without tracking what it appended),
  // and a seek that reconstructed state by a different route would be a
  // second implementation of the thing we are demonstrating.
  const seek = useCallback(
    (targetMs: number) => {
      const clamped = Math.max(0, Math.min(targetMs, durationMs));
      resetStreamState();
      setHistory([]);
      setPlanMode(true);
      cursor.current = 0;
      while (cursor.current < entries.length && entries[cursor.current].t <= clamped) {
        applyEntry(entries[cursor.current]);
        cursor.current += 1;
      }
      setPositionMs(clamped);
    },
    [applyEntry, durationMs, entries, resetStreamState, setHistory, setPlanMode],
  );

  useEffect(() => {
    if (!playing || !entries.length) return;
    const timer = window.setInterval(() => {
      setPositionMs((current) => {
        const next = current + TICK_MS * speed;
        while (cursor.current < entries.length && entries[cursor.current].t <= next) {
          applyEntry(entries[cursor.current]);
          cursor.current += 1;
        }
        if (cursor.current >= entries.length) {
          setPlaying(false);
          return durationMs;
        }
        return next;
      });
    }, TICK_MS);
    return () => window.clearInterval(timer);
  }, [playing, speed, entries, applyEntry, durationMs]);

  const toggle = useCallback(() => {
    // Pressing play on a finished replay starts it over rather than
    // doing nothing -- the end state is the most likely moment for
    // someone to want a second look.
    if (!playing && cursor.current >= entries.length && entries.length) {
      seek(0);
    }
    setPlaying((value) => !value);
  }, [playing, entries.length, seek]);

  const restart = useCallback(() => {
    seek(0);
    setPlaying(true);
  }, [seek]);

  return {
    meta,
    loadFailed,
    ready: entries.length > 0,
    playing,
    speed,
    setSpeed,
    positionMs,
    durationMs,
    finished: entries.length > 0 && cursor.current >= entries.length,
    toggle,
    seek,
    restart,
    messages: live.messages,
    terminalLines: live.terminalLines,
    planSteps: live.planSteps,
    planUpdatedAt: live.planUpdatedAt,
    planPhase: live.planPhase,
    planMode: live.planMode,
    previousPlans: live.previousPlans,
    fileEditLog: live.fileEditLog,
  };
}
