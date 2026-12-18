"use client";

import { useEffect, useRef } from "react";
import { Icon } from "@iconify/react";
import type { GalleryImage } from "@/lib/types";

interface GalleryReviewLightboxProps {
  images: GalleryImage[];
  currentIndex: number | null;
  onClose: () => void;
  onPrev: () => void;
  onNext: () => void;
  onToggleFavorite: (img: GalleryImage) => void;
  onDelete: (img: GalleryImage) => void;
  returnFocusTo?: HTMLElement | null;
}

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function GalleryReviewLightbox({
  images,
  currentIndex,
  onClose,
  onPrev,
  onNext,
  onToggleFavorite,
  onDelete,
  returnFocusTo,
}: GalleryReviewLightboxProps) {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const prevReturnFocusRef = useRef<HTMLElement | null>(null);
  const wasOpenRef = useRef(false);

  const isOpen = currentIndex !== null && currentIndex >= 0 && currentIndex < images.length;
  const current = isOpen ? images[currentIndex] : null;

  useEffect(() => {
    if (isOpen && !wasOpenRef.current) {
      prevReturnFocusRef.current = returnFocusTo ?? (document.activeElement as HTMLElement | null);
      wasOpenRef.current = true;
      const frame = requestAnimationFrame(() => {
        closeBtnRef.current?.focus();
      });
      return () => cancelAnimationFrame(frame);
    }
    if (!isOpen && wasOpenRef.current) {
      wasOpenRef.current = false;
      const target = returnFocusTo ?? prevReturnFocusRef.current;
      if (target && target.isConnected) {
        target.focus();
      }
      prevReturnFocusRef.current = null;
    }
  }, [isOpen, returnFocusTo]);

  useEffect(() => {
    if (!isOpen) return;

    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
        return;
      }
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        onPrev();
        return;
      }
      if (e.key === "ArrowRight") {
        e.preventDefault();
        onNext();
        return;
      }
      if (e.key === "Tab" && dialogRef.current) {
        const focusable = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)
        );
        if (focusable.length === 0) {
          e.preventDefault();
          return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        const active = document.activeElement as HTMLElement | null;

        if (e.shiftKey) {
          if (!active || active === first || !dialogRef.current.contains(active)) {
            e.preventDefault();
            last.focus();
          }
        } else if (!active || active === last || !dialogRef.current.contains(active)) {
          e.preventDefault();
          first.focus();
        }
      }
    }

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isOpen, onClose, onPrev, onNext]);

  if (!isOpen || !current || currentIndex === null) return null;

  const hasPrev = currentIndex > 0;
  const hasNext = currentIndex < images.length - 1;

  return (
    <div
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label={`Photo preview: ${current.keyword}`}
      className="fixed inset-0 z-50 bg-black/90 backdrop-blur-sm flex flex-col justify-between p-3 sm:p-5"
      onClick={onClose}
    >
      {/* Top bar */}
      <div
        className="flex items-center justify-between gap-3 text-white"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="min-w-0 flex-1">
          <p className="text-sm font-semibold truncate">{current.keyword}</p>
          <p className="text-xs text-white/70">
            {currentIndex + 1} / {images.length} · {current.width}×{current.height}
          </p>
        </div>

        <button
          ref={closeBtnRef}
          type="button"
          onClick={onClose}
          aria-label="Close preview"
          className="min-w-[44px] min-h-[44px] rounded-xl bg-white/10 hover:bg-white/20 text-white flex items-center justify-center transition-colors cursor-pointer"
        >
          <Icon icon="solar:close-circle-bold" width={24} />
        </button>
      </div>

      {/* Image + Prev/Next */}
      <div
        className="relative flex-1 min-h-0 flex items-center justify-center my-2"
        onClick={(e) => e.stopPropagation()}
      >
        <button
          type="button"
          onClick={onPrev}
          disabled={!hasPrev}
          aria-label="Previous photo"
          className="min-w-[44px] min-h-[44px] rounded-full bg-white/15 hover:bg-white/25 text-white flex items-center justify-center transition-colors disabled:opacity-25 disabled:cursor-not-allowed cursor-pointer shrink-0 mr-2"
        >
          <Icon icon="solar:alt-arrow-left-bold" width={24} />
        </button>

        <div className="flex-1 min-w-0 h-full flex items-center justify-center">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src={current.public_url}
            alt={current.keyword}
            className="max-w-full max-h-[72vh] object-contain rounded-lg"
          />
        </div>

        <button
          type="button"
          onClick={onNext}
          disabled={!hasNext}
          aria-label="Next photo"
          className="min-w-[44px] min-h-[44px] rounded-full bg-white/15 hover:bg-white/25 text-white flex items-center justify-center transition-colors disabled:opacity-25 disabled:cursor-not-allowed cursor-pointer shrink-0 ml-2"
        >
          <Icon icon="solar:alt-arrow-right-bold" width={24} />
        </button>
      </div>

      {/* Bottom actions */}
      <div
        className="flex items-center justify-center gap-4 pb-1"
        onClick={(e) => e.stopPropagation()}
      >
        <button
          type="button"
          onClick={() => onToggleFavorite(current)}
          aria-label={current.is_favorite ? "Remove from favorites" : "Add to favorites"}
          aria-pressed={current.is_favorite}
          className={`min-w-[44px] min-h-[44px] px-4 rounded-xl flex items-center gap-2 text-sm font-semibold transition-colors cursor-pointer ${
            current.is_favorite
              ? "bg-bad text-white"
              : "bg-white/15 hover:bg-white/25 text-white"
          }`}
        >
          <Icon
            icon={current.is_favorite ? "solar:heart-bold" : "solar:heart-linear"}
            width={20}
          />
          <span>{current.is_favorite ? "Favorited" : "Favorite"}</span>
        </button>

        <button
          type="button"
          onClick={() => onDelete(current)}
          aria-label="Delete photo"
          className="min-w-[44px] min-h-[44px] px-4 rounded-xl bg-white/15 hover:bg-bad text-white flex items-center gap-2 text-sm font-semibold transition-colors cursor-pointer"
        >
          <Icon icon="solar:trash-bin-trash-bold" width={20} />
          <span>Delete</span>
        </button>
      </div>
    </div>
  );
}
