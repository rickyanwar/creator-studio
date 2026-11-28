"use client";

import useSWR from "swr";
import { getPromptPolishHealth } from "@/lib/api";

const providerLabels: Record<string, string> = {
  configured: "Configured",
  reachable: "Reachable",
  cooldown: "Cooling down",
  unreachable: "Unreachable",
  not_configured: "Not configured",
};

function formatDateTime(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function PromptPolishSettingsCard() {
  const { data: health, error } = useSWR(
    "prompt-polish-health",
    () => getPromptPolishHealth().then((response) => response.data),
    { refreshInterval: 60000 },
  );

  return (
    <section className="bg-surface border border-line rounded-[14px] p-5 space-y-4">
      <div>
        <h2 className="text-base font-semibold text-text">Mode 8 prompt preparation</h2>
        <p className="text-xs text-text2 mt-1">
          Uses ChatGPT CLI with high reasoning and 9Router Codex as a fallback. Prompts written directly by ChatGPT CLI go to Google Flow. A failed clip check can trigger a rewrite.
        </p>
      </div>
      {error ? (
        <p className="text-xs text-bad">Could not load prompt preparation status.</p>
      ) : health ? (
        <div className="bg-surface2 border border-line rounded-lg p-3 space-y-3">
          <dl className="grid grid-cols-2 sm:grid-cols-3 gap-3 text-xs">
            <div>
              <dt className="text-text2">ChatGPT CLI</dt>
              <dd className="font-semibold text-text">{providerLabels[health.service.chatgpt ?? ""] ?? "—"}</dd>
            </div>
            <div>
              <dt className="text-text2">9Router Codex</dt>
              <dd className="font-semibold text-text">{providerLabels[health.service.codex ?? ""] ?? "—"}</dd>
            </div>
            <div>
              <dt className="text-text2">Last prepared</dt>
              <dd className="font-semibold text-text">{health.last_ok ? formatDateTime(health.last_ok) : "Never"}</dd>
            </div>
            <div>
              <dt className="text-text2">Ideas prepared</dt>
              <dd className="font-semibold text-text">{health.ideas.prepared}</dd>
            </div>
            <div>
              <dt className="text-text2">Ideas waiting</dt>
              <dd className="font-semibold text-text">{health.ideas.waiting}</dd>
            </div>
            <div>
              <dt className="text-text2">Failed (24 h)</dt>
              <dd className="font-semibold text-text">{health.ideas.failed_24h}</dd>
            </div>
          </dl>
          {health.problems.length > 0 && (
            <ul className="list-disc list-inside text-xs text-bad">
              {health.problems.map((problem) => (
                <li key={problem}>{problem.replaceAll("_", " ")}</li>
              ))}
            </ul>
          )}
        </div>
      ) : (
        <p className="text-xs text-text2">Loading prompt preparation status…</p>
      )}
    </section>
  );
}
