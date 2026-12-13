"use client";

import { Icon } from "@iconify/react";
import type { FacebookPhotoIdeaRef } from "@/lib/types";

function hasMetric(value: number | null | undefined): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function formatMetricValue(value: number | null | undefined): string {
  return hasMetric(value) ? value.toLocaleString() : "unavailable";
}

function safeExternalUrl(raw?: string | null): string | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.toString() : null;
  } catch {
    return null;
  }
}

export interface FacebookIdeaMetricsProps {
  idea: Pick<
    FacebookPhotoIdeaRef,
    "source_likes" | "source_reactions" | "source_comments" | "source_post_url"
  >;
}

/** Read-only source engagement counts and validated source post link for FB photo ideas. */
export function FacebookIdeaMetrics({ idea }: FacebookIdeaMetricsProps) {
  const postUrl = safeExternalUrl(idea.source_post_url);
  const hasAnyMetric =
    hasMetric(idea.source_likes) ||
    hasMetric(idea.source_reactions) ||
    hasMetric(idea.source_comments);

  if (!hasAnyMetric && !postUrl) return null;

  return (
    <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 mt-1 text-[11px] text-text2">
      {hasAnyMetric && (
        <>
          <span>Likes: {formatMetricValue(idea.source_likes)}</span>
          <span>Reactions: {formatMetricValue(idea.source_reactions)}</span>
          <span>Comments: {formatMetricValue(idea.source_comments)}</span>
        </>
      )}
      {postUrl && (
        <a
          href={postUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex items-center gap-0.5 text-pri hover:underline"
        >
          <span>Source post</span>
          <Icon icon="solar:arrow-right-up-linear" width={11} aria-hidden="true" />
        </a>
      )}
    </div>
  );
}
