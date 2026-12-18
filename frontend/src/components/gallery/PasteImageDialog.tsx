"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Icon } from "@iconify/react";
import { uploadGalleryImage } from "@/lib/api";
import { imageFromPasteEvent, MAX_UPLOAD_BYTES, MIN_SIDE } from "@/lib/clipboardImage";
import type { GalleryImage, GalleryPerson } from "@/lib/types";

export interface PasteImageDialogProps {
  file: File | null;
  people: GalleryPerson[];
  defaultPerson?: string;
  onClose: () => void;
  onUploaded: (image: GalleryImage) => void;
}

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function PasteImageDialog({
  file,
  people,
  defaultPerson = "",
  onClose,
  onUploaded,
}: PasteImageDialogProps) {
  const titleId = useId();
  const inputId = useId();
  const datalistId = useId();

  const [activeFile, setActiveFile] = useState<File | null>(file);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [dimensions, setDimensions] = useState<{ width: number; height: number } | null>(null);
  const [imageError, setImageError] = useState<string | null>(null);
  const [keyword, setKeyword] = useState(defaultPerson);
  const [busy, setBusy] = useState(false);
  const [serverError, setServerError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const prevFocusRef = useRef<HTMLElement | null>(null);
  const wasOpenRef = useRef(false);
  const submitInFlightRef = useRef(false);
  const busyRef = useRef(false);
  busyRef.current = busy || submitInFlightRef.current;

  // Sync controlled `file` prop and reset per-file image state
  useEffect(() => {
    setActiveFile(file);
    setDimensions(null);
    setImageError(null);
    setServerError(null);
    if (!file) {
      setBusy(false);
      submitInFlightRef.current = false;
    }
  }, [file]);

  // Create and revoke object URL whenever activeFile changes or component unmounts
  useEffect(() => {
    if (!activeFile) {
      setPreviewUrl(null);
      return;
    }
    const url = URL.createObjectURL(activeFile);
    setPreviewUrl(url);
    return () => {
      URL.revokeObjectURL(url);
    };
  }, [activeFile]);

  const isOpen = activeFile !== null;

  // Manage open/close focus initialization and restoration
  useEffect(() => {
    if (isOpen && !wasOpenRef.current) {
      setKeyword(defaultPerson);
      prevFocusRef.current = document.activeElement as HTMLElement | null;
      wasOpenRef.current = true;
      const frame = requestAnimationFrame(() => {
        inputRef.current?.focus();
      });
      return () => cancelAnimationFrame(frame);
    }
    if (!isOpen && wasOpenRef.current) {
      wasOpenRef.current = false;
      const target = prevFocusRef.current;
      prevFocusRef.current = null;
      if (target && target.isConnected) {
        target.focus();
      }
    }
  }, [isOpen, defaultPerson]);

  // Replace picture on paste while open and not busy
  useEffect(() => {
    if (!isOpen) return;

    function handlePaste(e: ClipboardEvent) {
      const nextFile = imageFromPasteEvent(e);
      if (!nextFile) return;
      e.preventDefault();
      e.stopPropagation();
      if (busyRef.current) return;
      setActiveFile(nextFile);
      setDimensions(null);
      setImageError(null);
      setServerError(null);
    }

    window.addEventListener("paste", handlePaste);
    return () => window.removeEventListener("paste", handlePaste);
  }, [isOpen]);

  // Keyboard handling: Escape to close, Tab/Shift+Tab focus trap
  useEffect(() => {
    if (!isOpen) return;

    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        if (!busyRef.current) {
          onClose();
        }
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
  }, [isOpen, onClose]);

  const trimmedKeyword = keyword.trim();
  const tooSmall =
    dimensions !== null &&
    (dimensions.width < MIN_SIDE || dimensions.height < MIN_SIDE);
  const tooLarge = activeFile !== null && activeFile.size > MAX_UPLOAD_BYTES;
  const isKnownPerson =
    trimmedKeyword.length > 0 &&
    people.some((p) => p.keyword.trim().toLowerCase() === trimmedKeyword.toLowerCase());
  const isNewName = trimmedKeyword.length > 0 && !isKnownPerson;

  const canSave =
    Boolean(activeFile) &&
    Boolean(trimmedKeyword) &&
    !tooSmall &&
    !tooLarge &&
    !imageError &&
    !busy;

  const handleSave = useCallback(async () => {
    if (!activeFile || !trimmedKeyword || tooSmall || tooLarge || imageError) return;
    if (submitInFlightRef.current) return;

    submitInFlightRef.current = true;
    setBusy(true);
    setServerError(null);

    try {
      const res = await uploadGalleryImage(activeFile, trimmedKeyword);
      onUploaded(res.data);
    } catch (err: unknown) {
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      setServerError(typeof detail === "string" && detail ? detail : "Upload failed. Please try again.");
    } finally {
      submitInFlightRef.current = false;
      setBusy(false);
    }
  }, [activeFile, trimmedKeyword, tooSmall, tooLarge, imageError, onUploaded]);

  if (!isOpen || !activeFile) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 backdrop-blur-sm p-4"
      onClick={() => {
        if (!busyRef.current) onClose();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="bg-surface border border-line rounded-[16px] w-full max-w-md p-5 shadow-xl space-y-4"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between gap-3">
          <h2 id={titleId} className="text-base font-bold text-text">
            Add photo to gallery
          </h2>
          <button
            type="button"
            onClick={() => {
              if (!busyRef.current) onClose();
            }}
            disabled={busy}
            aria-label="Close dialog"
            className="min-w-[36px] min-h-[36px] rounded-lg text-text2 hover:text-text hover:bg-surface2 inline-flex items-center justify-center cursor-pointer disabled:opacity-40"
          >
            <Icon icon="solar:close-circle-bold" width={20} />
          </button>
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            void handleSave();
          }}
          className="space-y-4"
        >
          {/* Image preview + real pixel dimensions */}
          <div className="rounded-xl border border-line bg-surface2 overflow-hidden">
            <div className="aspect-[4/3] w-full flex items-center justify-center bg-surface2 overflow-hidden">
              {previewUrl && !imageError ? (
                /* eslint-disable-next-line @next/next/no-img-element */
                <img
                  src={previewUrl}
                  alt="Pasted photo preview"
                  onLoad={(e) => {
                    setDimensions({
                      width: e.currentTarget.naturalWidth,
                      height: e.currentTarget.naturalHeight,
                    });
                  }}
                  onError={() => {
                    setImageError("Could not read this image file.");
                  }}
                  className="max-w-full max-h-full object-contain"
                />
              ) : (
                <div className="text-xs text-bad p-4 text-center">
                  {imageError || "Loading preview…"}
                </div>
              )}
            </div>

            <div className="px-3 py-2 border-t border-line/70 flex items-center justify-between text-xs text-text2">
              <span>
                {dimensions
                  ? `${dimensions.width} × ${dimensions.height} px`
                  : "Checking size…"}
              </span>
              <span>{(activeFile.size / (1024 * 1024)).toFixed(1)} MB</span>
            </div>
          </div>

          {/* Client-side size/file validation errors */}
          {tooSmall && dimensions && (
            <p
              role="alert"
              className="text-xs font-medium text-bad bg-bad-soft border border-bad/30 rounded-xl px-3 py-2.5"
            >
              This photo is too small ({dimensions.width}x{dimensions.height}). Open the full-size photo first, then copy it.
            </p>
          )}

          {tooLarge && (
            <p
              role="alert"
              className="text-xs font-medium text-bad bg-bad-soft border border-bad/30 rounded-xl px-3 py-2.5"
            >
              This photo is larger than 20 MB. Choose a smaller file.
            </p>
          )}

          {/* Person keyword field */}
          <div className="space-y-1.5">
            <label htmlFor={inputId} className="block text-xs font-semibold text-text">
              Who is in the photo?
            </label>
            <input
              ref={inputRef}
              id={inputId}
              type="text"
              list={datalistId}
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              disabled={busy}
              placeholder="e.g. Marc Marquez"
              className="w-full min-h-[44px] px-3 rounded-xl border border-line bg-surface text-text text-sm focus:outline-none focus:ring-2 focus:ring-pri"
            />
            <datalist id={datalistId}>
              {people.map((p) => (
                <option key={p.keyword} value={p.keyword} />
              ))}
            </datalist>
            {isNewName && (
              <p className="text-xs text-amber-600 dark:text-amber-400 font-medium">
                New name
              </p>
            )}
          </div>

          {/* Server error */}
          {serverError && (
            <p
              role="alert"
              className="text-xs font-medium text-bad bg-bad-soft border border-bad/30 rounded-xl px-3 py-2.5"
            >
              {serverError}
            </p>
          )}

          <div className="flex items-center justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={onClose}
              disabled={busy}
              className="btn-secondary min-h-[44px] px-4 text-sm disabled:opacity-45"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={!canSave}
              className="btn-primary min-h-[44px] px-4 text-sm inline-flex items-center gap-2 disabled:opacity-45 disabled:cursor-not-allowed"
            >
              {busy && <Icon icon="svg-spinners:ring-resize" width={16} />}
              <span>{busy ? "Saving…" : "Save"}</span>
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
