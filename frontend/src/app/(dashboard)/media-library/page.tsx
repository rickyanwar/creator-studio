"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Icon } from "@iconify/react";
import {
  deleteMediaLibraryItem,
  listMediaLibrary,
  uploadMediaLibrary,
} from "@/lib/api";
import type { MediaLibraryItem } from "@/lib/types";

type MediaKind = "music" | "overlay";

const KIND_CONFIG: Record<
  MediaKind,
  { title: string; accept: string; emptyText: string; placeholder: string }
> = {
  music: {
    title: "Music",
    accept: ".mp3,.m4a,.aac,.wav,.ogg",
    emptyText: "No music tracks uploaded yet.",
    placeholder: "e.g. Upbeat racing beat",
  },
  overlay: {
    title: "Green-screen overlays",
    accept: ".mp4,.mov,.webm",
    emptyText: "No green-screen overlays uploaded yet.",
    placeholder: "e.g. Subscribe CTA overlay",
  },
};

function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "0:00";
  const total = Math.round(seconds);
  const m = Math.floor(total / 60);
  const s = String(total % 60).padStart(2, "0");
  return `${m}:${s}`;
}

function formatSizeMb(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "0.00 MB";
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function extractError(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0] as { msg?: unknown };
    if (typeof first?.msg === "string" && first.msg.trim()) return first.msg;
  }
  return fallback;
}

function DeleteActions({
  confirming,
  deleting,
  onAsk,
  onCancel,
  onConfirm,
}: {
  confirming: boolean;
  deleting: boolean;
  onAsk: () => void;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  if (!confirming) {
    return (
      <button type="button" onClick={onAsk} className="btn-ghost h-8 px-2.5 text-xs text-bad hover:bg-bad-soft">
        <Icon icon="solar:trash-bin-trash-bold-duotone" width={16} />
        Delete
      </button>
    );
  }
  return (
    <div className="flex items-center gap-2 shrink-0">
      <button type="button" disabled={deleting} onClick={onConfirm} className="btn-error h-8 px-3 text-xs">
        {deleting ? "Deleting…" : "Confirm delete"}
      </button>
      <button type="button" disabled={deleting} onClick={onCancel} className="btn-secondary h-8 px-3 text-xs">
        Cancel
      </button>
    </div>
  );
}

function MediaItemRow({
  item,
  confirming,
  deleting,
  onAskDelete,
  onCancelDelete,
  onConfirmDelete,
}: {
  item: MediaLibraryItem;
  confirming: boolean;
  deleting: boolean;
  onAskDelete: () => void;
  onCancelDelete: () => void;
  onConfirmDelete: () => void;
}) {
  return (
    <div className="rounded-xl border border-hairline bg-surface2/40 p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="text-sm font-semibold text-text-primary truncate">{item.name}</p>
          <p className="text-xs text-text-secondary tabular-nums mt-0.5">
            {formatDuration(item.duration_s)} · {formatSizeMb(item.size_bytes)}
          </p>
        </div>
        <DeleteActions
          confirming={confirming}
          deleting={deleting}
          onAsk={onAskDelete}
          onCancel={onCancelDelete}
          onConfirm={onConfirmDelete}
        />
      </div>
      {item.kind === "music" ? (
        <audio controls preload="metadata" src={item.url} className="w-full" />
      ) : (
        <video controls muted playsInline preload="metadata" src={item.url} className="w-full max-h-56 rounded-lg bg-black" />
      )}
    </div>
  );
}

function MediaUploadForm({ kind, onUploaded }: { kind: MediaKind; onUploaded: () => Promise<void> }) {
  const cfg = KIND_CONFIG[kind];
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [name, setName] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);

  useEffect(() => {
    setUploadError(null);
  }, [kind]);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim() || !file) return;
    setUploading(true);
    setUploadError(null);
    try {
      await uploadMediaLibrary(kind, name.trim(), file);
      setName("");
      setFile(null);
      if (fileInputRef.current) fileInputRef.current.value = "";
      await onUploaded();
    } catch (err) {
      setUploadError(extractError(err, "Upload failed."));
    } finally {
      setUploading(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} className="card space-y-4">
      <h2 className="text-base font-semibold text-text-primary">Upload {cfg.title.toLowerCase()}</h2>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <div>
          <label htmlFor={`media-name-${kind}`} className="label">Name</label>
          <input
            id={`media-name-${kind}`}
            type="text"
            className="input w-full"
            placeholder={cfg.placeholder}
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </div>
        <div>
          <label htmlFor={`media-file-${kind}`} className="label">File ({cfg.accept})</label>
          <input
            ref={fileInputRef}
            id={`media-file-${kind}`}
            type="file"
            accept={cfg.accept}
            className="input w-full file:mr-3 file:rounded file:border-0 file:bg-surface2 file:px-2.5 file:py-1 file:text-xs file:font-semibold file:text-text-primary"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
          />
        </div>
      </div>
      {uploadError && (
        <div role="alert" className="rounded-lg border border-bad/30 bg-bad-soft px-3 py-2 text-xs text-bad">
          {uploadError}
        </div>
      )}
      <div className="flex justify-end">
        <button type="submit" disabled={uploading || !name.trim() || !file} className="btn-primary">
          {uploading ? "Uploading…" : "Upload"}
        </button>
      </div>
    </form>
  );
}

function MediaItemList({
  kind,
  items,
  loading,
  onDeleted,
}: {
  kind: MediaKind;
  items: MediaLibraryItem[];
  loading: boolean;
  onDeleted: () => Promise<void>;
}) {
  const cfg = KIND_CONFIG[kind];
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null);
  const [deletingId, setDeletingId] = useState<number | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  useEffect(() => {
    setDeleteError(null);
    setConfirmDeleteId(null);
  }, [kind]);

  async function handleDelete(id: number) {
    setDeletingId(id);
    setDeleteError(null);
    try {
      await deleteMediaLibraryItem(id);
      setConfirmDeleteId(null);
      await onDeleted();
    } catch (err) {
      setDeleteError(extractError(err, "Couldn't delete item."));
    } finally {
      setDeletingId(null);
    }
  }

  return (
    <section className="card space-y-4">
      <h2 className="text-base font-semibold text-text-primary">{cfg.title} ({items.length})</h2>
      {deleteError && (
        <div role="alert" className="rounded-lg border border-bad/30 bg-bad-soft px-3 py-2 text-xs text-bad">
          {deleteError}
        </div>
      )}
      {loading ? (
        <p className="text-sm text-text-secondary">Loading…</p>
      ) : items.length === 0 ? (
        <p className="text-sm text-text-secondary italic">{cfg.emptyText}</p>
      ) : (
        <div className="space-y-3">
          {items.map((item) => (
            <MediaItemRow
              key={item.id}
              item={item}
              confirming={confirmDeleteId === item.id}
              deleting={deletingId === item.id}
              onAskDelete={() => { setDeleteError(null); setConfirmDeleteId(item.id); }}
              onCancelDelete={() => setConfirmDeleteId(null)}
              onConfirmDelete={() => handleDelete(item.id)}
            />
          ))}
        </div>
      )}
    </section>
  );
}

export default function MediaLibraryPage() {
  const [activeTab, setActiveTab] = useState<MediaKind>("music");
  const [musicItems, setMusicItems] = useState<MediaLibraryItem[]>([]);
  const [overlayItems, setOverlayItems] = useState<MediaLibraryItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadAll = useCallback(async () => {
    setLoadError(null);
    try {
      const [musicRes, overlayRes] = await Promise.all([listMediaLibrary("music"), listMediaLibrary("overlay")]);
      setMusicItems(musicRes.data);
      setOverlayItems(overlayRes.data);
    } catch (err) {
      setLoadError(extractError(err, "Couldn't load media library."));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const currentItems = activeTab === "music" ? musicItems : overlayItems;
  const tabs: { key: MediaKind; label: string }[] = [
    { key: "music", label: `Music (${musicItems.length})` },
    { key: "overlay", label: `Green-screen overlays (${overlayItems.length})` },
  ];

  return (
    <div className="space-y-6 max-w-[1100px] pb-20">
      <div className="space-y-1">
        <h1 className="text-[26px] font-bold text-text tracking-tight">Media library</h1>
        <p className="text-sm text-text2">Shared music tracks and green-screen overlays used by YouTube clip enhancements.</p>
      </div>
      <div className="rounded-xl border border-info/30 bg-info-soft px-4 py-3 text-xs text-info flex items-start gap-2.5">
        <Icon icon="solar:info-circle-bold-duotone" width={18} className="shrink-0 mt-0.5" />
        <p>Only upload music you are allowed to use (royalty-free / licensed). Overlays should use a pure green (#00FF00) background.</p>
      </div>
      {loadError && (
        <div role="alert" className="rounded-xl border border-bad/30 bg-bad-soft px-4 py-3 text-xs text-bad">{loadError}</div>
      )}
      <div role="tablist" aria-label="Media library categories" className="flex gap-2 border-b border-line pb-2">
        {tabs.map((tab) => (
          <button
            key={tab.key}
            type="button"
            role="tab"
            aria-selected={activeTab === tab.key}
            onClick={() => setActiveTab(tab.key)}
            className={`px-4 py-2 rounded-lg text-sm font-semibold transition-colors ${
              activeTab === tab.key ? "bg-pri text-pri-fg" : "bg-surface text-text2 border border-line hover:bg-surface2 hover:text-text"
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>
      <div className="space-y-5">
        <MediaUploadForm kind={activeTab} onUploaded={loadAll} />
        <MediaItemList kind={activeTab} items={currentItems} loading={loading} onDeleted={loadAll} />
      </div>
    </div>
  );
}
