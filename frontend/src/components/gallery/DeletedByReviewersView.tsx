"use client";

import { useCallback, useEffect, useState } from "react";
import { Icon } from "@iconify/react";
import { formatDistanceToNowStrict } from "date-fns";
import { listGalleryImages, restoreGalleryImage } from "@/lib/api";
import { getThumbUrl } from "@/lib/thumb";
import type { GalleryImage } from "@/lib/types";
import type { ToastData } from "@/components/ui/Toast";

const PAGE_SIZE = 60;

function parseServerDate(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const normalized = /([zZ]|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`;
  const d = new Date(normalized);
  return Number.isNaN(d.getTime()) ? null : d;
}

function formatDeletedAt(iso: string | null | undefined): string {
  const d = parseServerDate(iso);
  if (!d) return "Unknown time";
  try {
    return formatDistanceToNowStrict(d, { addSuffix: true });
  } catch {
    return d.toLocaleString();
  }
}

interface DeletedByReviewersViewProps {
  onRestored: () => void;
  onNotify: (message: string, type?: ToastData["type"]) => void;
}

export function DeletedByReviewersView({
  onRestored,
  onNotify,
}: DeletedByReviewersViewProps) {
  const [images, setImages] = useState<GalleryImage[]>([]);
  const [total, setTotal] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [restoringIds, setRestoringIds] = useState<Set<number>>(new Set());

  const loadPage = useCallback(async (mode: "reset" | "more", currentCount: number) => {
    if (mode === "reset") {
      setLoading(true);
      setError(null);
    } else {
      setLoadingMore(true);
    }

    try {
      const offset = mode === "reset" ? 0 : currentCount;
      const res = await listGalleryImages({
        deleted: true,
        limit: PAGE_SIZE,
        offset,
      });
      const fetched = res.data.images ?? [];
      const nextTotal = res.data.total ?? 0;

      if (mode === "reset") {
        setImages(fetched);
        setHasMore(fetched.length >= PAGE_SIZE && fetched.length < nextTotal);
      } else {
        setImages((prev) => {
          const seen = new Set(prev.map((i) => i.id));
          const merged = [...prev, ...fetched.filter((i) => !seen.has(i.id))];
          setHasMore(fetched.length >= PAGE_SIZE && merged.length < nextTotal);
          return merged;
        });
      }
      setTotal(nextTotal);
    } catch (err: unknown) {
      const status = (err as { response?: { status?: number } })?.response?.status;
      if (status !== 401) {
        if (mode === "reset") {
          setError("Could not load deleted photos.");
        } else {
          onNotify("Could not load more deleted photos.", "error");
        }
      }
    } finally {
      setLoading(false);
      setLoadingMore(false);
    }
  }, [onNotify]);

  useEffect(() => {
    void loadPage("reset", 0);
  }, [loadPage]);

  async function handleRestore(img: GalleryImage) {
    if (restoringIds.has(img.id)) return;
    setRestoringIds((prev) => new Set(prev).add(img.id));

    try {
      await restoreGalleryImage(img.id);
      setImages((prev) => prev.filter((item) => item.id !== img.id));
      setTotal((prev) => Math.max(0, prev - 1));
      onNotify("Photo restored to gallery.", "success");
      onRestored();
    } catch (err: unknown) {
      const status = (err as { response?: { status?: number } })?.response?.status;
      const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      if (status === 409) {
        onNotify(detail || "Cannot restore: image file is no longer on disk.", "error");
      } else if (status !== 401) {
        onNotify(detail || "Could not restore photo. Please try again.", "error");
      }
    } finally {
      setRestoringIds((prev) => {
        const next = new Set(prev);
        next.delete(img.id);
        return next;
      });
    }
  }

  return (
    <section aria-label="Deleted by reviewers" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 bg-surface border border-line rounded-[14px] px-4 py-3">
        <div>
          <h2 className="text-sm font-semibold text-text">
            Deleted by reviewers ({total.toLocaleString()})
          </h2>
          <p className="text-xs text-text2">
            Soft-deleted photos whose files are still available on disk, newest deletion first.
          </p>
        </div>

        <button
          type="button"
          onClick={() => void loadPage("reset", 0)}
          disabled={loading}
          className="h-9 px-3 rounded-[9px] border border-line bg-surface hover:bg-surface2 text-text text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer disabled:opacity-50"
        >
          <Icon icon="solar:refresh-bold-duotone" width={15} className={loading ? "animate-spin" : ""} />
          <span>Refresh</span>
        </button>
      </div>

      {loading ? (
        <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 gap-3">
          {Array.from({ length: 10 }, (_, idx) => (
            <div key={idx} className="rounded-[12px] border border-line bg-surface p-2 space-y-2 animate-pulse">
              <div className="aspect-[4/3] rounded-lg bg-surface2" />
              <div className="h-3 bg-surface2 rounded w-2/3" />
              <div className="h-8 bg-surface2 rounded w-full" />
            </div>
          ))}
        </div>
      ) : error ? (
        <div className="bg-surface border border-line rounded-[14px] p-8 text-center space-y-3">
          <Icon icon="solar:danger-triangle-bold-duotone" width={34} className="mx-auto text-bad" />
          <p className="text-sm font-semibold text-text">{error}</p>
          <button
            type="button"
            onClick={() => void loadPage("reset", 0)}
            className="btn-primary text-xs"
          >
            Retry
          </button>
        </div>
      ) : images.length === 0 ? (
        <div className="bg-surface border border-line rounded-[14px] p-10 text-center text-text2 space-y-2">
          <Icon icon="solar:trash-bin-minimalistic-bold-duotone" width={38} className="mx-auto opacity-40" />
          <p className="text-sm font-medium text-text">No deleted photos waiting to be restored.</p>
          <p className="text-xs text-text2">Photos removed by reviewers appear here while their files remain on disk.</p>
        </div>
      ) : (
        <>
          <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 gap-3">
            {images.map((img) => {
              const restoring = restoringIds.has(img.id);
              const thumbSrc = getThumbUrl(img.public_url, 480) ?? img.public_url;
              const deletedAtDate = parseServerDate(img.deleted_at);

              return (
                <div
                  key={img.id}
                  className="bg-surface border border-line rounded-[12px] overflow-hidden flex flex-col"
                >
                  <div className="relative aspect-[4/3] bg-surface2 border-b border-line flex items-center justify-center overflow-hidden">
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img
                      src={thumbSrc}
                      alt={img.keyword}
                      loading="lazy"
                      decoding="async"
                      onError={(e) => {
                        if (
                          img.public_url &&
                          e.currentTarget.src !== new URL(img.public_url, window.location.href).href
                        ) {
                          e.currentTarget.src = img.public_url;
                        }
                      }}
                      className="w-full h-full object-contain"
                    />
                  </div>

                  <div className="p-2.5 flex-1 flex flex-col justify-between gap-2.5">
                    <div className="space-y-0.5 min-w-0">
                      <p className="text-xs font-semibold text-text truncate">{img.keyword}</p>
                      <p className="text-[11px] text-text2 truncate">
                        Deleted by <span className="font-medium text-text">{img.deleted_by || "Unknown"}</span>
                      </p>
                      <p
                        className="text-[11px] text-text2 truncate"
                        title={deletedAtDate ? deletedAtDate.toLocaleString() : undefined}
                      >
                        {formatDeletedAt(img.deleted_at)}
                      </p>
                    </div>

                    <button
                      type="button"
                      onClick={() => void handleRestore(img)}
                      disabled={restoring}
                      className="w-full h-9 px-3 rounded-[8px] border border-line bg-surface hover:bg-pri-soft hover:border-pri/40 hover:text-pri-text text-text text-xs font-semibold inline-flex items-center justify-center gap-1.5 transition-colors cursor-pointer disabled:opacity-50"
                    >
                      {restoring ? (
                        <>
                          <Icon icon="svg-spinners:ring-resize" width={14} />
                          <span>Restoring…</span>
                        </>
                      ) : (
                        <>
                          <Icon icon="solar:restart-bold-duotone" width={15} />
                          <span>Restore</span>
                        </>
                      )}
                    </button>
                  </div>
                </div>
              );
            })}
          </div>

          {hasMore && (
            <div className="flex justify-center pt-2">
              <button
                type="button"
                onClick={() => void loadPage("more", images.length)}
                disabled={loadingMore}
                className="btn-secondary text-xs"
              >
                {loadingMore ? "Loading…" : "Load more"}
              </button>
            </div>
          )}
        </>
      )}
    </section>
  );
}
