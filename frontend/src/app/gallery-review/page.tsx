"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Icon } from "@iconify/react";
import {
  bulkDeleteGalleryImages,
  bulkSetGalleryImagesFavorite,
  bulkSetGalleryImagesReviewed,
  deleteGalleryImage,
  deleteGalleryImageKeepalive,
  listGalleryImages,
  listGalleryNiches,
  listGalleryPeople,
  setGalleryImageFavorite,
} from "@/lib/api";
import { readClipboardImage } from "@/lib/clipboardImage";
import { useSession } from "@/lib/session";
import { getThumbUrl } from "@/lib/thumb";
import { usePasteImage } from "@/lib/usePasteImage";
import type { GalleryImage, GalleryPerson } from "@/lib/types";
import {
  BULK_DELETE_MAX_IDS,
  GALLERY_REVIEW_PAGE_SIZE,
  UNDO_DELETE_DELAY_MS,
  chunkIds,
  computeDisplayTotal,
  computeNextOffset,
  mergeGalleryPage,
  removeImageForUndo,
  restoreImageFromUndo,
  type PendingDeleteEntry,
} from "@/lib/galleryReview";
import ConfirmDialog from "@/components/ui/ConfirmDialog";
import { CheckedBadge } from "@/components/gallery/CheckedBadge";
import { SELECTED_BOX_CLASS, photoFrameClass } from "@/components/gallery/photoFrame";
import { FavoriteButton } from "@/components/gallery/FavoriteButton";
import { GalleryReviewLightbox } from "@/components/gallery/GalleryReviewLightbox";
import { PasteImageDialog } from "@/components/gallery/PasteImageDialog";
import { SelectionBar } from "@/components/gallery/SelectionBar";

interface PendingDeleteRecord {
  entry: PendingDeleteEntry;
  timeoutId: ReturnType<typeof setTimeout>;
  filterEpoch: number;
}

interface InFlightDeleteRecord {
  entry: PendingDeleteEntry;
  filterEpoch: number;
}

interface BannerMessage {
  text: string;
  type: "error" | "success";
}

export default function GalleryReviewPage() {
  const router = useRouter();
  const { username, role, loading: sessionLoading, error: sessionError, retry: retrySession } = useSession();

  // Filters
  const [niches, setNiches] = useState<string[]>([]);
  const [people, setPeople] = useState<GalleryPerson[]>([]);
  const [niche, setNiche] = useState("");
  const [person, setPerson] = useState("");
  const [shotType, setShotType] = useState("");
  const [favoritesOnly, setFavoritesOnly] = useState(false);
  const [reviewStatus, setReviewStatus] = useState<"" | "unreviewed" | "reviewed">("");

  // Gallery data & pagination
  const [images, setImages] = useState<GalleryImage[]>([]);
  const [serverTotal, setServerTotal] = useState<number | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [initialLoading, setInitialLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loadMoreError, setLoadMoreError] = useState<string | null>(null);

  // Undo & delete tracking
  const [pendingCount, setPendingCount] = useState(0);
  const [undoToastId, setUndoToastId] = useState<number | null>(null);
  const [message, setMessage] = useState<BannerMessage | null>(null);

  // Select mode & bulk delete
  const [selectMode, setSelectMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const [confirmBulkOpen, setConfirmBulkOpen] = useState(false);
  const [bulkDeleting, setBulkDeleting] = useState(false);
  const [bulkUpdating, setBulkUpdating] = useState(false);

  // Lightbox
  const [previewIndex, setPreviewIndex] = useState<number | null>(null);
  const [lightboxTriggerEl, setLightboxTriggerEl] = useState<HTMLElement | null>(null);

  // Paste / upload photo
  const [pasteFile, setPasteFile] = useState<File | null>(null);
  const [lastPerson, setLastPerson] = useState("");
  const [peopleRefreshKey, setPeopleRefreshKey] = useState(0);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // Refs for race-free timers, offsets, and keepalive flushes
  const imagesRef = useRef<GalleryImage[]>([]);
  imagesRef.current = images;
  const ranksRef = useRef<Map<number, number>>(new Map());
  const rankSeqRef = useRef(0);
  const prependRankSeqRef = useRef(-1);
  const filterEpochRef = useRef(0);
  const requestSeqRef = useRef(0);
  const pendingDeletesRef = useRef<Map<number, PendingDeleteRecord>>(new Map());
  const inFlightDeletesRef = useRef<Map<number, InFlightDeleteRecord>>(new Map());
  const favoriteInFlightRef = useRef<Set<number>>(new Set());
  const photoButtonRefs = useRef<Map<number, HTMLButtonElement>>(new Map());
  const autoLoadKeyRef = useRef<string>("");

  const syncPendingCount = useCallback(() => {
    setPendingCount(pendingDeletesRef.current.size + inFlightDeletesRef.current.size);
  }, []);

  const showMessage = useCallback((text: string, type: BannerMessage["type"] = "error") => {
    setMessage({ text, type });
  }, []);

  useEffect(() => {
    if (!message) return;
    const t = setTimeout(() => setMessage(null), 4000);
    return () => clearTimeout(t);
  }, [message]);

  // Redirect unauthenticated users to /login
  useEffect(() => {
    if (!sessionLoading && !sessionError && !role) {
      router.replace("/login");
    }
  }, [sessionLoading, sessionError, role, router]);

  // Load niches once authenticated
  useEffect(() => {
    if (!role) return;
    let cancelled = false;
    listGalleryNiches()
      .then((res) => {
        if (!cancelled && Array.isArray(res.data)) {
          setNiches(res.data as string[]);
        }
      })
      .catch(() => {
        // Non-fatal: niche dropdown simply stays at "All niches"
      });
    return () => {
      cancelled = true;
    };
  }, [role]);

  // Load people whenever niche changes or after a photo upload
  useEffect(() => {
    if (!role) return;
    let cancelled = false;
    listGalleryPeople(niche || undefined)
      .then((res) => {
        if (!cancelled && Array.isArray(res.data)) {
          setPeople(res.data);
        }
      })
      .catch(() => {
        if (!cancelled) setPeople([]);
      });
    return () => {
      cancelled = true;
    };
  }, [role, niche, peopleRefreshKey]);

  // Commit a single delete to the backend (used after 5s timer expires)
  const commitSingleDelete = useCallback(
    async (id: number) => {
      const record = pendingDeletesRef.current.get(id);
      if (!record) return;
      pendingDeletesRef.current.delete(id);
      inFlightDeletesRef.current.set(id, {
        entry: record.entry,
        filterEpoch: record.filterEpoch,
      });
      syncPendingCount();

      // Update undo toast to next pending delete if any
      setUndoToastId((curr) => {
        if (curr !== id) return curr;
        const keys = Array.from(pendingDeletesRef.current.keys());
        return keys.length > 0 ? keys[keys.length - 1] : null;
      });

      try {
        await deleteGalleryImage(id);
        inFlightDeletesRef.current.delete(id);
        syncPendingCount();
        if (record.filterEpoch === filterEpochRef.current) {
          setServerTotal((prev) => (prev === null ? prev : Math.max(0, prev - 1)));
        }
      } catch (err: unknown) {
        inFlightDeletesRef.current.delete(id);
        syncPendingCount();
        const status = (err as { response?: { status?: number } })?.response?.status;
        if (status === 401) return;
        if (record.filterEpoch === filterEpochRef.current) {
          setImages((prev) => restoreImageFromUndo(prev, record.entry, ranksRef.current));
        }
        showMessage("Failed to delete photo. It has been restored.", "error");
      }
    },
    [showMessage, syncPendingCount]
  );

  // Flush all pending undo deletes immediately using fetch(..., { keepalive: true })
  const flushPendingDeletes = useCallback(() => {
    const entries = Array.from(pendingDeletesRef.current.entries());
    if (entries.length === 0) return;

    pendingDeletesRef.current.clear();
    setUndoToastId(null);

    for (const [id, record] of entries) {
      clearTimeout(record.timeoutId);
      inFlightDeletesRef.current.set(id, {
        entry: record.entry,
        filterEpoch: record.filterEpoch,
      });
    }
    syncPendingCount();

    for (const [id, record] of entries) {
      deleteGalleryImageKeepalive(id)
        .then((res) => {
          inFlightDeletesRef.current.delete(id);
          syncPendingCount();
          if (res.ok) {
            if (record.filterEpoch === filterEpochRef.current) {
              setServerTotal((prev) => (prev === null ? prev : Math.max(0, prev - 1)));
            }
            return;
          }
          if (res.status === 401 && typeof window !== "undefined") {
            localStorage.removeItem("token");
            window.location.href = "/login";
            return;
          }
          if (record.filterEpoch === filterEpochRef.current) {
            setImages((prev) => restoreImageFromUndo(prev, record.entry, ranksRef.current));
          }
          showMessage("Failed to delete photo. It has been restored.", "error");
        })
        .catch(() => {
          inFlightDeletesRef.current.delete(id);
          syncPendingCount();
          if (record.filterEpoch === filterEpochRef.current) {
            setImages((prev) => restoreImageFromUndo(prev, record.entry, ranksRef.current));
          }
          showMessage("Failed to delete photo. It has been restored.", "error");
        });
    }
  }, [showMessage, syncPendingCount]);

  // Flush pending deletes when tab/page is hidden or left
  useEffect(() => {
    function handlePageHide() {
      flushPendingDeletes();
    }
    function handleVisibilityChange() {
      if (document.visibilityState === "hidden") {
        flushPendingDeletes();
      }
    }
    window.addEventListener("pagehide", handlePageHide);
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      window.removeEventListener("pagehide", handlePageHide);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      flushPendingDeletes();
    };
  }, [flushPendingDeletes]);

  const fetchPage = useCallback(
    async (mode: "reset" | "more") => {
      if (!role) return;
      const reqSeq = ++requestSeqRef.current;
      const epoch = filterEpochRef.current;
      // Photos whose heart/check state changed away from the active filter stay on screen
      // on single-item toggles, so exclude them from the server pagination count.
      const countOnServer = (list: GalleryImage[]) =>
        list.filter((img) => {
          if (favoritesOnly && !img.is_favorite) return false;
          if (reviewStatus === "reviewed" && !img.is_reviewed) return false;
          if (reviewStatus === "unreviewed" && img.is_reviewed) return false;
          return true;
        }).length;

      const offset =
        mode === "reset"
          ? 0
          : computeNextOffset(
              countOnServer(imagesRef.current),
              pendingDeletesRef.current.size + inFlightDeletesRef.current.size
            );

      if (mode === "reset") {
        setInitialLoading(true);
        setLoadError(null);
        setLoadMoreError(null);
      } else {
        setLoadingMore(true);
        setLoadMoreError(null);
      }

      const reviewedParam =
        reviewStatus === "reviewed" ? true : reviewStatus === "unreviewed" ? false : undefined;

      try {
        const res = await listGalleryImages({
          niche: niche || undefined,
          keyword: person || undefined,
          shot_type: shotType || undefined,
          favorite: favoritesOnly ? true : undefined,
          reviewed: reviewedParam,
          limit: GALLERY_REVIEW_PAGE_SIZE,
          offset,
        });

        if (reqSeq !== requestSeqRef.current || epoch !== filterEpochRef.current) {
          return;
        }

        const fetched = res.data.images ?? [];
        const total = res.data.total ?? 0;

        for (const img of fetched) {
          if (!ranksRef.current.has(img.id)) {
            ranksRef.current.set(img.id, rankSeqRef.current++);
          }
        }

        const excludedIds = new Set<number>([
          ...Array.from(pendingDeletesRef.current.keys()),
          ...Array.from(inFlightDeletesRef.current.keys()),
        ]);

        const nextList =
          mode === "reset"
            ? fetched.filter((img) => !excludedIds.has(img.id))
            : mergeGalleryPage(imagesRef.current, fetched, excludedIds);

        setImages(nextList);
        setServerTotal(total);
        const pendingTotal =
          pendingDeletesRef.current.size + inFlightDeletesRef.current.size;
        setHasMore(
          fetched.length >= GALLERY_REVIEW_PAGE_SIZE &&
            computeNextOffset(countOnServer(nextList), pendingTotal) < total
        );
      } catch (err: unknown) {
        if (reqSeq !== requestSeqRef.current || epoch !== filterEpochRef.current) {
          return;
        }
        const status = (err as { response?: { status?: number } })?.response?.status;
        if (status === 401) return;
        if (mode === "reset") {
          setLoadError("Could not load gallery photos. Please try again.");
        } else {
          setLoadMoreError("Could not load more photos.");
        }
      } finally {
        if (reqSeq === requestSeqRef.current && epoch === filterEpochRef.current) {
          setInitialLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [role, niche, person, shotType, favoritesOnly, reviewStatus]
  );

  // Reset and load first page whenever role becomes ready or any filter changes
  useEffect(() => {
    if (!role) return;
    flushPendingDeletes();
    filterEpochRef.current += 1;
    autoLoadKeyRef.current = "";
    ranksRef.current = new Map();
    rankSeqRef.current = 0;
    prependRankSeqRef.current = -1;
    setImages([]);
    setServerTotal(null);
    setHasMore(false);
    setSelectMode(false);
    setSelectedIds(new Set());
    setPreviewIndex(null);
    void fetchPage("reset");
  }, [role, niche, person, shotType, favoritesOnly, reviewStatus, fetchPage, flushPendingDeletes]);

  function handleNicheChange(nextNiche: string) {
    setNiche(nextNiche);
    setPerson("");
  }

  function handleResetFilters() {
    setNiche("");
    setPerson("");
    setShotType("");
    setFavoritesOnly(false);
    setReviewStatus("");
  }

  function handleLogout() {
    flushPendingDeletes();
    localStorage.removeItem("token");
    router.replace("/login");
  }

  async function handleToggleFavorite(img: GalleryImage) {
    if (favoriteInFlightRef.current.has(img.id)) return;
    favoriteInFlightRef.current.add(img.id);

    const prevFav = img.is_favorite;
    const prevReviewed = img.is_reviewed;
    const nextFav = !prevFav;
    setImages((prev) =>
      prev.map((item) =>
        item.id === img.id
          ? { ...item, is_favorite: nextFav, ...(nextFav ? { is_reviewed: true } : {}) }
          : item
      )
    );

    try {
      await setGalleryImageFavorite(img.id, nextFav);
    } catch (err: unknown) {
      const status = (err as { response?: { status?: number } })?.response?.status;
      if (status !== 401) {
        setImages((prev) =>
          prev.map((item) =>
            item.id === img.id ? { ...item, is_favorite: prevFav, is_reviewed: prevReviewed } : item
          )
        );
        showMessage("Could not update favorite. Reverted.", "error");
      }
    } finally {
      favoriteInFlightRef.current.delete(img.id);
    }
  }

  function handleDeleteSingle(img: GalleryImage) {
    if (pendingDeletesRef.current.has(img.id) || inFlightDeletesRef.current.has(img.id)) {
      return;
    }

    // Keep lightbox positioned on an adjacent photo if deleting from preview
    const currentList = imagesRef.current;
    const removedIdx = currentList.findIndex((item) => item.id === img.id);
    if (previewIndex !== null && removedIdx !== -1) {
      if (currentList.length <= 1) {
        setPreviewIndex(null);
      } else if (previewIndex === removedIdx) {
        setPreviewIndex(
          removedIdx >= currentList.length - 1 ? removedIdx - 1 : removedIdx
        );
      } else if (removedIdx < previewIndex) {
        setPreviewIndex(previewIndex - 1);
      }
    }

    const { nextItems, entry } = removeImageForUndo(currentList, img.id, ranksRef.current);
    if (!entry) return;

    setImages(nextItems);
    setSelectedIds((prev) => {
      if (!prev.has(img.id)) return prev;
      const next = new Set(prev);
      next.delete(img.id);
      return next;
    });

    const epoch = filterEpochRef.current;
    const timeoutId = setTimeout(() => {
      void commitSingleDelete(img.id);
    }, UNDO_DELETE_DELAY_MS);

    pendingDeletesRef.current.set(img.id, {
      entry,
      timeoutId,
      filterEpoch: epoch,
    });
    syncPendingCount();
    setUndoToastId(img.id);
  }

  function handleUndoDelete(id: number) {
    const record = pendingDeletesRef.current.get(id);
    if (!record) return;

    clearTimeout(record.timeoutId);
    pendingDeletesRef.current.delete(id);
    syncPendingCount();

    if (record.filterEpoch === filterEpochRef.current) {
      setImages((prev) => restoreImageFromUndo(prev, record.entry, ranksRef.current));
    }

    const remainingKeys = Array.from(pendingDeletesRef.current.keys());
    setUndoToastId(remainingKeys.length > 0 ? remainingKeys[remainingKeys.length - 1] : null);
  }

  function toggleSelectPhoto(id: number) {
    if (bulkDeleting || bulkUpdating) return;
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function handleConfirmBulkDelete() {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      setConfirmBulkOpen(false);
      return;
    }

    setBulkDeleting(true);
    const chunks = chunkIds(ids, BULK_DELETE_MAX_IDS);
    let totalDeleted = 0;

    try {
      for (const chunk of chunks) {
        const res = await bulkDeleteGalleryImages(chunk);
        const deletedCount = res.data?.deleted ?? chunk.length;
        totalDeleted += deletedCount;

        const chunkSet = new Set(chunk);
        setImages((prev) => prev.filter((img) => !chunkSet.has(img.id)));
        setSelectedIds((prev) => {
          const next = new Set(prev);
          for (const id of chunk) next.delete(id);
          return next;
        });
        setServerTotal((prev) => (prev === null ? prev : Math.max(0, prev - deletedCount)));
      }

      setConfirmBulkOpen(false);
      setSelectMode(false);
      showMessage(`Deleted ${totalDeleted} ${totalDeleted === 1 ? "photo" : "photos"}.`, "success");
    } catch (err: unknown) {
      const status = (err as { response?: { status?: number } })?.response?.status;
      setConfirmBulkOpen(false);
      if (status !== 401) {
        showMessage("Bulk delete failed for remaining photos. Please try again.", "error");
      }
    } finally {
      setBulkDeleting(false);
    }
  }

  async function runBulkImageUpdate(options: {
    request: (chunk: number[]) => Promise<{ data?: { ids?: number[] } }>;
    patch: Partial<GalleryImage>;
    removesFromGrid: boolean;
    successMessage: (appliedCount: number) => string;
  }) {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) return;

    setBulkUpdating(true);
    const chunks = chunkIds(ids, BULK_DELETE_MAX_IDS);
    let appliedCount = 0;
    let processedInputCount = 0;

    try {
      for (const chunk of chunks) {
        const res = await options.request(chunk);
        const returnedIds = res.data?.ids ?? [];
        const returnedSet = new Set(returnedIds);
        appliedCount += returnedSet.size;
        processedInputCount += chunk.length;

        if (options.removesFromGrid) {
          setImages((prev) => prev.filter((img) => !returnedSet.has(img.id)));
          setServerTotal((prev) =>
            prev === null ? prev : Math.max(0, prev - returnedSet.size)
          );
        } else {
          setImages((prev) =>
            prev.map((img) =>
              returnedSet.has(img.id) ? { ...img, ...options.patch } : img
            )
          );
        }

        setSelectedIds((prev) => {
          const next = new Set(prev);
          for (const id of chunk) next.delete(id);
          return next;
        });
      }

      showMessage(options.successMessage(appliedCount), "success");
    } catch (err: unknown) {
      const status = (err as { response?: { status?: number } })?.response?.status;
      if (status !== 401) {
        const failedCount = ids.length - processedInputCount;
        showMessage(
          `Could not update ${failedCount} ${failedCount === 1 ? "photo" : "photos"}. Please try again.`,
          "error"
        );
      }
    } finally {
      setBulkUpdating(false);
    }
  }

  function handleBulkFavorite(isFavorite: boolean) {
    return runBulkImageUpdate({
      request: (chunk) => bulkSetGalleryImagesFavorite(chunk, isFavorite),
      patch: isFavorite ? { is_favorite: true, is_reviewed: true } : { is_favorite: false },
      removesFromGrid:
        (favoritesOnly && !isFavorite) || (reviewStatus === "unreviewed" && isFavorite),
      successMessage: (appliedCount) =>
        isFavorite
          ? `${appliedCount} ${appliedCount === 1 ? "photo" : "photos"} marked as favorite.`
          : `${appliedCount} ${appliedCount === 1 ? "photo" : "photos"} removed from favorites.`,
    });
  }

  function handleBulkReview(isReviewed: boolean) {
    return runBulkImageUpdate({
      request: (chunk) => bulkSetGalleryImagesReviewed(chunk, isReviewed),
      patch: { is_reviewed: isReviewed },
      removesFromGrid:
        (reviewStatus === "unreviewed" && isReviewed) ||
        (reviewStatus === "reviewed" && !isReviewed),
      successMessage: (appliedCount) =>
        isReviewed
          ? `${appliedCount} ${appliedCount === 1 ? "photo" : "photos"} marked as checked.`
          : `Check removed from ${appliedCount} ${appliedCount === 1 ? "photo" : "photos"}.`,
    });
  }

  function handlePhotoTap(img: GalleryImage, idx: number, triggerEl: HTMLButtonElement) {
    if (selectMode) {
      toggleSelectPhoto(img.id);
      return;
    }
    setLightboxTriggerEl(triggerEl);
    setPreviewIndex(idx);
  }

  usePasteImage({
    enabled: Boolean(role) && !confirmBulkOpen && previewIndex === null && pasteFile === null,
    onImage: (file) => setPasteFile(file),
    onNotImage: () => showMessage("That is a link. Right-click the photo and choose Copy image.", "error"),
  });

  async function handlePasteButtonClick() {
    try {
      const file = await readClipboardImage();
      if (!file) {
        showMessage("Copy a photo first, then press Ctrl+V (Cmd+V on a Mac).", "error");
        return;
      }
      setPasteFile(file);
    } catch {
      showMessage("Copy a photo first, then press Ctrl+V (Cmd+V on a Mac).", "error");
    }
  }

  function handleChooseFile(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    setPasteFile(file);
  }

  function fitsActiveFilters(img: GalleryImage): boolean {
    if (shotType || favoritesOnly) return false;
    if (reviewStatus === "unreviewed") return false;
    if (person && img.keyword.toLowerCase() !== person.toLowerCase()) return false;
    if (niche) {
      const matched = people.find(
        (p) => p.keyword.toLowerCase() === img.keyword.toLowerCase()
      );
      if (!matched || matched.niche !== niche) return false;
    }
    return true;
  }

  function handleUploaded(image: GalleryImage) {
    setLastPerson(image.keyword);
    setPasteFile(null);

    if (fitsActiveFilters(image)) {
      ranksRef.current.set(image.id, prependRankSeqRef.current--);
      setImages((prev) => [image, ...prev.filter((item) => item.id !== image.id)]);
      setServerTotal((prev) => (prev === null ? 1 : prev + 1));
    }

    showMessage(`Photo added to ${image.keyword}.`, "success");
    setPeopleRefreshKey((k) => k + 1);
  }

  const hasActiveFilters = Boolean(niche || person || shotType || favoritesOnly || reviewStatus);
  const displayTotal = computeDisplayTotal(serverTotal, pendingCount);

  useEffect(() => {
    if (images.length > 0) {
      autoLoadKeyRef.current = "";
      return;
    }
    if (
      !role ||
      initialLoading ||
      loadingMore ||
      loadError ||
      loadMoreError ||
      bulkDeleting ||
      bulkUpdating ||
      serverTotal === null ||
      displayTotal <= 0
    ) {
      return;
    }
    const key = `${filterEpochRef.current}:${serverTotal}`;
    if (autoLoadKeyRef.current === key) return;
    autoLoadKeyRef.current = key;
    void fetchPage("more");
  }, [
    role,
    initialLoading,
    loadingMore,
    loadError,
    loadMoreError,
    bulkDeleting,
    bulkUpdating,
    images.length,
    serverTotal,
    displayTotal,
    fetchPage,
  ]);

  if (sessionError) {
    return (
      <div className="min-h-screen bg-default text-text flex items-center justify-center p-6">
        <div className="card max-w-sm w-full text-center space-y-4">
          <p className="text-sm font-semibold text-text">Could not verify session</p>
          <p className="text-xs text-text2">{sessionError}</p>
          <div className="flex items-center justify-center gap-2">
            <button type="button" onClick={retrySession} className="btn-primary text-xs">
              Retry
            </button>
            <button type="button" onClick={handleLogout} className="btn-secondary text-xs">
              Log out
            </button>
          </div>
        </div>
      </div>
    );
  }

  if (sessionLoading || !role) {
    return (
      <div className="min-h-screen bg-default text-text flex items-center justify-center p-6">
        <div className="flex items-center gap-2 text-sm text-text2">
          <Icon icon="svg-spinners:ring-resize" width={18} />
          <span>Loading…</span>
        </div>
      </div>
    );
  }

  const currentPreviewImg = previewIndex !== null ? images[previewIndex] : undefined;
  const lightboxReturnTarget =
    (currentPreviewImg && photoButtonRefs.current.get(currentPreviewImg.id)) || lightboxTriggerEl;
  const bulkActionBusy = bulkDeleting || bulkUpdating;
  const selectedImages = images.filter((img) => selectedIds.has(img.id));
  const allChecked =
    selectedImages.length > 0 && selectedImages.every((img) => Boolean(img.is_reviewed));
  const allFavorite =
    selectedImages.length > 0 && selectedImages.every((img) => Boolean(img.is_favorite));

  return (
    <div className="min-h-screen bg-default text-text pb-36 sm:pb-28">
      {/* ── Minimal Sticky Header ── */}
      <header className="sticky top-0 z-30 bg-surface/95 backdrop-blur-md border-b border-line">
        <div className="max-w-7xl mx-auto px-3 sm:px-6 h-16 flex items-center justify-between gap-3">
          <div className="min-w-0">
            <h1 className="text-lg sm:text-xl font-bold text-text tracking-tight truncate">
              Gallery review
            </h1>
            <p className="text-xs text-text2 truncate">
              {serverTotal !== null
                ? `${displayTotal.toLocaleString()} ${displayTotal === 1 ? "photo" : "photos"}`
                : "Curate gallery photos"}
            </p>
          </div>

          <div className="flex items-center gap-2 shrink-0">
            {username && (
              <span className="hidden sm:inline-flex items-center px-2.5 py-1 rounded-full bg-surface2 border border-line text-xs font-medium text-text2">
                {username}
              </span>
            )}
            <button
              type="button"
              onClick={handleLogout}
              className="min-h-[44px] px-3.5 rounded-xl border border-line bg-surface hover:bg-surface2 text-text text-sm font-medium inline-flex items-center gap-1.5 transition-colors cursor-pointer"
            >
              <Icon icon="solar:logout-3-bold-duotone" width={18} />
              <span>Log out</span>
            </button>
          </div>
        </div>
      </header>

      <main className="max-w-7xl mx-auto px-3 sm:px-6 py-4 space-y-4">
        {/* ── Filter Bar & Select Toggle ── */}
        <section
          aria-label="Gallery filters"
          className="bg-surface border border-line rounded-[14px] p-3 sm:p-4 space-y-3"
        >
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-2.5">
            <label className="flex flex-col gap-1 text-xs font-semibold text-text2">
              Niche
              <select
                aria-label="Filter by niche"
                value={niche}
                onChange={(e) => handleNicheChange(e.target.value)}
                className="min-h-[44px] px-3 rounded-xl border border-line bg-surface text-text text-sm font-normal"
              >
                <option value="">All niches</option>
                {niches.map((n) => (
                  <option key={n} value={n}>
                    {n}
                  </option>
                ))}
              </select>
            </label>

            <label className="flex flex-col gap-1 text-xs font-semibold text-text2">
              Person
              <select
                aria-label="Filter by person"
                value={person}
                onChange={(e) => setPerson(e.target.value)}
                className="min-h-[44px] px-3 rounded-xl border border-line bg-surface text-text text-sm font-normal"
              >
                <option value="">All people</option>
                {people.map((p) => (
                  <option key={p.keyword} value={p.keyword}>
                    {p.keyword} ({p.count})
                  </option>
                ))}
              </select>
            </label>

            <label className="flex flex-col gap-1 text-xs font-semibold text-text2">
              Shot type
              <select
                aria-label="Filter by shot type"
                value={shotType}
                onChange={(e) => setShotType(e.target.value)}
                className="min-h-[44px] px-3 rounded-xl border border-line bg-surface text-text text-sm font-normal"
              >
                <option value="">Any shot</option>
                <option value="portrait">Portrait</option>
                <option value="action">Action</option>
              </select>
            </label>

            <div className="flex flex-col gap-1">
              <label className="flex flex-col gap-1 text-xs font-semibold text-text2">
                Status
                <select
                  aria-label="Filter by status"
                  value={reviewStatus}
                  onChange={(e) =>
                    setReviewStatus(e.target.value as "" | "unreviewed" | "reviewed")
                  }
                  className="min-h-[44px] px-3 rounded-xl border border-line bg-surface text-text text-sm font-normal"
                >
                  <option value="">All photos</option>
                  <option value="unreviewed">Not checked yet</option>
                  <option value="reviewed">Checked</option>
                </select>
              </label>
              <p className="text-[11px] text-text2 leading-snug">
                Green frame: checked. Yellow frame: not checked yet. Cards use checked photos first. Favorites are a hint: the AI may pick a better one.
              </p>
            </div>

            <div className="flex items-start lg:pt-5 gap-2">
              <button
                type="button"
                onClick={() => setFavoritesOnly((v) => !v)}
                aria-pressed={favoritesOnly}
                className={`flex-1 min-h-[44px] px-3 rounded-xl border text-sm font-medium inline-flex items-center justify-center gap-2 transition-colors cursor-pointer ${
                  favoritesOnly
                    ? "bg-bad-soft border-bad/40 text-bad font-semibold"
                    : "bg-surface border-line text-text hover:bg-surface2"
                }`}
              >
                <Icon
                  icon={favoritesOnly ? "solar:heart-bold" : "solar:heart-linear"}
                  width={18}
                />
                <span>Favorites only</span>
              </button>

              <button
                type="button"
                disabled={bulkActionBusy}
                onClick={() => {
                  setSelectMode((v) => !v);
                  setSelectedIds(new Set());
                }}
                aria-pressed={selectMode}
                className={`min-h-[44px] px-3.5 rounded-xl border text-sm font-semibold inline-flex items-center justify-center gap-1.5 transition-colors cursor-pointer shrink-0 disabled:opacity-45 disabled:cursor-not-allowed ${
                  selectMode
                    ? "bg-pri text-pri-fg border-pri"
                    : "bg-surface border-line text-text hover:bg-surface2"
                }`}
              >
                <Icon
                  icon={selectMode ? "solar:close-circle-bold" : "solar:checklist-minimalistic-bold"}
                  width={18}
                />
                <span>{selectMode ? "Cancel" : "Select"}</span>
              </button>
            </div>
          </div>

          <div className="pt-1 border-t border-line/60 space-y-1.5">
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => void handlePasteButtonClick()}
                className="min-h-[44px] px-3.5 rounded-xl border border-line bg-surface hover:bg-surface2 text-text text-sm font-medium inline-flex items-center gap-2 transition-colors cursor-pointer"
              >
                <Icon icon="solar:clipboard-add-bold-duotone" width={18} />
                <span>Paste photo</span>
              </button>

              <input
                ref={fileInputRef}
                type="file"
                accept="image/*"
                className="hidden"
                onChange={handleChooseFile}
              />
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                className="min-h-[44px] px-3.5 rounded-xl border border-line bg-surface hover:bg-surface2 text-text text-sm font-medium inline-flex items-center gap-2 transition-colors cursor-pointer"
              >
                <Icon icon="solar:upload-bold-duotone" width={18} />
                <span>Choose file</span>
              </button>
            </div>

            <p className="hidden sm:block text-xs text-text2">
              Tip: right-click a photo in your browser, choose Copy image, then press Ctrl+V here.
            </p>
          </div>

          {username && (
            <div className="flex items-center justify-between text-xs text-text2 pt-1 border-t border-line sm:hidden">
              <span>Signed in as {username}</span>
              {hasActiveFilters && (
                <button
                  type="button"
                  onClick={handleResetFilters}
                  className="text-pri-text font-semibold hover:underline"
                >
                  Clear filters
                </button>
              )}
            </div>
          )}
        </section>

        {/* ── Status / Error Banner ── */}
        {message && (
          <div
            role={message.type === "error" ? "alert" : "status"}
            className={`px-4 py-3 rounded-xl text-sm font-medium flex items-center justify-between gap-3 border ${
              message.type === "error"
                ? "bg-bad-soft text-bad border-bad/30"
                : "bg-pri-soft text-pri-text border-pri/30"
            }`}
          >
            <span>{message.text}</span>
            <button
              type="button"
              onClick={() => setMessage(null)}
              aria-label="Dismiss message"
              className="p-1 opacity-80 hover:opacity-100 cursor-pointer"
            >
              <Icon icon="solar:close-circle-bold" width={18} />
            </button>
          </div>
        )}

        {/* ── Photos Grid / Loading / Empty / Error ── */}
        {initialLoading ? (
          <div
            aria-label="Loading gallery photos"
            className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6 gap-2.5 sm:gap-3"
          >
            {Array.from({ length: 12 }, (_, idx) => (
              <div
                key={idx}
                className="rounded-xl border border-line bg-surface overflow-hidden animate-pulse"
              >
                <div className="aspect-square bg-surface2" />
                <div className="p-2 flex items-center justify-between gap-2">
                  <div className="h-3 bg-surface2 rounded w-1/2" />
                  <div className="h-8 w-16 bg-surface2 rounded" />
                </div>
              </div>
            ))}
          </div>
        ) : loadError ? (
          <div className="bg-surface border border-line rounded-[14px] p-8 text-center space-y-3">
            <Icon icon="solar:danger-triangle-bold-duotone" width={36} className="mx-auto text-bad" />
            <p className="text-sm font-semibold text-text">{loadError}</p>
            <button
              type="button"
              onClick={() => void fetchPage("reset")}
              className="btn-primary text-sm min-h-[44px]"
            >
              Retry
            </button>
          </div>
        ) : images.length === 0 ? (
          <div className="bg-surface border border-line rounded-[14px] p-10 text-center space-y-3 text-text2">
            <Icon icon="solar:gallery-wide-bold-duotone" width={40} className="mx-auto opacity-40" />
            <p className="text-sm font-medium text-text">
              {hasActiveFilters
                ? "No photos match the selected filters."
                : "No photos in the gallery yet."}
            </p>
            {hasActiveFilters && (
              <button
                type="button"
                onClick={handleResetFilters}
                className="btn-secondary text-sm min-h-[44px]"
              >
                Clear filters
              </button>
            )}
          </div>
        ) : (
          <>
            <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6 gap-2.5 sm:gap-3">
              {images.map((img, idx) => {
                const isSelected = selectedIds.has(img.id);
                const thumbSrc = getThumbUrl(img.public_url, 480) ?? img.public_url;
                return (
                  <article
                    key={img.id}
                    className={`rounded-xl bg-surface overflow-hidden flex flex-col transition-all ${photoFrameClass(
                      img.is_reviewed,
                      selectMode && isSelected
                    )}`}
                  >
                    <button
                      ref={(el) => {
                        if (el) photoButtonRefs.current.set(img.id, el);
                        else photoButtonRefs.current.delete(img.id);
                      }}
                      type="button"
                      onClick={(e) => handlePhotoTap(img, idx, e.currentTarget)}
                      aria-label={
                        selectMode
                          ? `${isSelected ? "Deselect" : "Select"} ${img.keyword} photo`
                          : `Preview ${img.keyword} photo`
                      }
                      aria-pressed={selectMode ? isSelected : undefined}
                      className="relative aspect-square w-full bg-surface2 overflow-hidden flex items-center justify-center cursor-pointer focus:outline-none focus-visible:ring-2 focus-visible:ring-pri"
                    >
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

                      {selectMode && (
                        <span
                          aria-hidden="true"
                          className={`absolute top-2 left-2 w-7 h-7 rounded-full border-2 flex items-center justify-center shadow-sm ${
                            isSelected
                              ? SELECTED_BOX_CLASS
                              : "bg-black/45 border-white text-transparent"
                          }`}
                        >
                          <Icon icon="solar:check-read-linear" width={16} />
                        </span>
                      )}

                      {img.is_reviewed && (
                        <CheckedBadge className="absolute top-2 right-2 z-10" />
                      )}
                    </button>

                    <div className="px-2 py-1.5 flex items-center justify-between gap-1 border-t border-line/60">
                      <span className="text-xs font-medium text-text truncate flex-1 min-w-0">
                        {img.keyword}
                      </span>

                      <div className="flex items-center shrink-0">
                        <FavoriteButton
                          isFavorite={img.is_favorite}
                          onToggle={() => void handleToggleFavorite(img)}
                          labelContext={img.keyword}
                          size="touch"
                        />
                        {!selectMode && (
                          <button
                            type="button"
                            onClick={() => handleDeleteSingle(img)}
                            aria-label={`Delete ${img.keyword} photo`}
                            title="Delete photo"
                            className="min-w-[44px] min-h-[44px] inline-flex items-center justify-center rounded-lg text-text2 hover:text-bad hover:bg-bad-soft transition-colors cursor-pointer"
                          >
                            <Icon icon="solar:trash-bin-trash-bold-duotone" width={19} />
                          </button>
                        )}
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>

            {/* ── Pagination Footer ── */}
            <div className="flex flex-col items-center gap-2 pt-2">
              <p className="text-xs text-text2">
                Showing {images.length.toLocaleString()} of {displayTotal.toLocaleString()}
              </p>

              {loadMoreError && (
                <p role="alert" className="text-xs text-bad">
                  {loadMoreError}
                </p>
              )}

              {hasMore && (
                <button
                  type="button"
                  onClick={() => void fetchPage("more")}
                  disabled={loadingMore}
                  className="btn-secondary min-h-[44px] px-6 text-sm"
                >
                  {loadingMore ? (
                    <>
                      <Icon icon="svg-spinners:ring-resize" width={16} />
                      <span>Loading…</span>
                    </>
                  ) : (
                    <span>Load more</span>
                  )}
                </button>
              )}
            </div>
          </>
        )}
      </main>

      {/* ── Select Mode Action Bar ── */}
      {selectMode && (
        <SelectionBar
          count={selectedIds.size}
          totalLoaded={images.length}
          busy={bulkActionBusy}
          allChecked={allChecked}
          allFavorite={allFavorite}
          onToggleAll={() =>
            setSelectedIds(
              images.length > 0 && selectedIds.size === images.length
                ? new Set()
                : new Set(images.map((i) => i.id))
            )
          }
          onToggleChecked={() => void handleBulkReview(!allChecked)}
          onToggleFavorite={() => void handleBulkFavorite(!allFavorite)}
          onDelete={() => setConfirmBulkOpen(true)}
          onCancel={() => {
            setSelectMode(false);
            setSelectedIds(new Set());
          }}
        />
      )}

      {/* ── 5-second Undo Toast ── */}
      {undoToastId !== null && (
        <div
          role="status"
          className={`fixed left-1/2 -translate-x-1/2 z-50 w-[calc(100%-24px)] max-w-sm ${
            selectMode ? "bottom-28 sm:bottom-20" : "bottom-5"
          }`}
        >
          <div className="flex items-center justify-between gap-3 rounded-xl bg-[#1C252E] text-white px-4 py-2.5 shadow-lg">
            <span className="text-sm font-medium">Deleted - Undo</span>
            <button
              type="button"
              onClick={() => handleUndoDelete(undoToastId)}
              className="min-h-[36px] px-3 rounded-lg bg-white/15 hover:bg-white/25 text-white text-sm font-semibold cursor-pointer"
            >
              Undo
            </button>
          </div>
        </div>
      )}

      {/* ── Bulk Delete Confirm Dialog ── */}
      <ConfirmDialog
        open={confirmBulkOpen}
        title={`Delete ${selectedIds.size} ${selectedIds.size === 1 ? "photo" : "photos"}?`}
        message="Selected photos will be removed from the gallery. An admin can restore them later if needed."
        confirmLabel={`Delete ${selectedIds.size}`}
        danger
        loading={bulkDeleting}
        onConfirm={() => void handleConfirmBulkDelete()}
        onCancel={() => !bulkDeleting && setConfirmBulkOpen(false)}
      />

      {/* ── Full-screen Preview Modal ── */}
      <GalleryReviewLightbox
        images={images}
        currentIndex={previewIndex}
        onClose={() => setPreviewIndex(null)}
        onPrev={() => setPreviewIndex((i) => (i === null ? null : Math.max(0, i - 1)))}
        onNext={() =>
          setPreviewIndex((i) => (i === null ? null : Math.min(images.length - 1, i + 1)))
        }
        onToggleFavorite={(img) => void handleToggleFavorite(img)}
        onDelete={handleDeleteSingle}
        returnFocusTo={lightboxReturnTarget}
      />

      {/* ── Paste / Upload Photo Dialog ── */}
      <PasteImageDialog
        file={pasteFile}
        people={people}
        defaultPerson={person || lastPerson}
        onClose={() => setPasteFile(null)}
        onUploaded={handleUploaded}
      />
    </div>
  );
}
