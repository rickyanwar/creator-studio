"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { Icon } from "@iconify/react";
import { getEnhanceOptions, listMediaLibrary } from "@/lib/api";
import {
  DEFAULT_YT_CLIP_ENHANCE,
  type EnhanceOptions,
  type MediaLibraryItem,
  type YtClipEnhance,
} from "@/lib/types";

type Props = {
  value: YtClipEnhance | null | undefined;
  onChange: (v: YtClipEnhance) => void;
};

type RadioOption<T extends string> = {
  value: T;
  label: string;
  disabled?: boolean;
};

function mergeEnhance(value: YtClipEnhance | null | undefined): YtClipEnhance {
  return {
    voiceover: { ...DEFAULT_YT_CLIP_ENHANCE.voiceover, ...(value?.voiceover ?? {}) },
    music: { ...DEFAULT_YT_CLIP_ENHANCE.music, ...(value?.music ?? {}) },
    glitch: value?.glitch ?? DEFAULT_YT_CLIP_ENHANCE.glitch,
    overlay: { ...DEFAULT_YT_CLIP_ENHANCE.overlay, ...(value?.overlay ?? {}) },
  };
}

function errorDetail(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return typeof detail === "string" && detail.trim() ? detail : fallback;
}

function hasAsset(items: MediaLibraryItem[], assetId: number | null): boolean {
  return assetId !== null && items.some((item) => item.id === assetId);
}

function useEnhanceData() {
  const [options, setOptions] = useState<EnhanceOptions | null>(null);
  const [musicItems, setMusicItems] = useState<MediaLibraryItem[]>([]);
  const [overlayItems, setOverlayItems] = useState<MediaLibraryItem[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    Promise.all([getEnhanceOptions(), listMediaLibrary("music"), listMediaLibrary("overlay")])
      .then(([optRes, musicRes, overlayRes]) => {
        if (cancelled) return;
        setOptions(optRes.data);
        setMusicItems(musicRes.data);
        setOverlayItems(overlayRes.data);
        setLoaded(true);
        setLoadError(null);
      })
      .catch((err) => {
        if (!cancelled) {
          setLoadError(errorDetail(err, "Couldn't load enhancement options or media library."));
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return { options, musicItems, overlayItems, loaded, loadError };
}

function RadioGroup<T extends string>({
  name,
  value,
  options,
  onChange,
}: {
  name: string;
  value: T;
  options: readonly RadioOption<T>[];
  onChange: (next: T) => void;
}) {
  return (
    <div className="flex flex-wrap gap-x-5 gap-y-2 pt-1">
      {options.map((opt) => (
        <label
          key={opt.value}
          className={`flex items-center gap-2 text-sm ${
            opt.disabled ? "cursor-not-allowed text-text-secondary opacity-60" : "cursor-pointer text-text-primary"
          }`}
        >
          <input
            type="radio"
            name={name}
            value={opt.value}
            checked={value === opt.value}
            disabled={opt.disabled}
            onChange={() => onChange(opt.value)}
            className="accent-pri"
          />
          <span>{opt.label}</span>
        </label>
      ))}
    </div>
  );
}

function VoiceoverControls({
  voiceover,
  options,
  onUpdate,
}: {
  voiceover: YtClipEnhance["voiceover"];
  options: EnhanceOptions | null;
  onUpdate: (patch: Partial<YtClipEnhance["voiceover"]>) => void;
}) {
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-1">
      <div>
        <label htmlFor="yt-enhance-language" className="label">Language</label>
        <select
          id="yt-enhance-language"
          className="input w-full"
          value={voiceover.language}
          onChange={(e) => onUpdate({ language: e.target.value })}
        >
          <option value="source">Original language</option>
          {(options?.languages ?? []).map((lang) => (
            <option key={lang} value={lang}>{lang}</option>
          ))}
        </select>
      </div>
      <div>
        <label htmlFor="yt-enhance-voice" className="label">Voice</label>
        <select
          id="yt-enhance-voice"
          className="input w-full"
          value={voiceover.voice}
          onChange={(e) => onUpdate({ voice: e.target.value })}
        >
          <option value="auto">Auto</option>
          {(options?.voices ?? []).map((v) => (
            <option key={v.name} value={v.name}>{`${v.name} — ${v.label} (${v.gender})`}</option>
          ))}
        </select>
      </div>
      <div className="sm:col-span-2">
        <span className="label">Original audio</span>
        <RadioGroup
          name="yt-enhance-original-audio"
          value={voiceover.original_audio}
          options={[{ value: "mute", label: "Mute" }, { value: "low", label: "Keep low" }]}
          onChange={(original_audio) => onUpdate({ original_audio })}
        />
      </div>
    </div>
  );
}

function VoiceoverSection({
  voiceover,
  options,
  onUpdate,
}: {
  voiceover: YtClipEnhance["voiceover"];
  options: EnhanceOptions | null;
  onUpdate: (patch: Partial<YtClipEnhance["voiceover"]>) => void;
}) {
  return (
    <div className="space-y-3 rounded-lg border border-hairline p-3.5">
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="text-sm font-medium text-text-primary">Voice-over</p>
          <p className="text-[11px] text-text-secondary mt-0.5">
            Replaces the speaker with an AI voice. Translated clips also get translated captions.
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={voiceover.enabled}
          aria-label="Toggle voice-over"
          onClick={() => onUpdate({ enabled: !voiceover.enabled })}
          className={`relative w-11 h-6 rounded-full transition-colors shrink-0 ${voiceover.enabled ? "bg-pri" : "bg-line"}`}
        >
          <span
            className={`absolute top-0.5 left-0.5 w-5 h-5 rounded-full bg-white transition-transform ${voiceover.enabled ? "translate-x-5" : ""}`}
          />
        </button>
      </div>
      {voiceover.enabled && <VoiceoverControls voiceover={voiceover} options={options} onUpdate={onUpdate} />}
    </div>
  );
}

function MusicControls({
  music,
  tracks,
  loaded,
  onUpdate,
}: {
  music: YtClipEnhance["music"];
  tracks: MediaLibraryItem[];
  loaded: boolean;
  onUpdate: (patch: Partial<YtClipEnhance["music"]>) => void;
}) {
  const missingTrack = loaded && music.mode === "track" && music.asset_id !== null && !hasAsset(tracks, music.asset_id);
  return (
    <>
      {music.mode === "track" && (
        <div>
          <label htmlFor="yt-enhance-music-track" className="label">Track</label>
          <select
            id="yt-enhance-music-track"
            className="input w-full"
            value={missingTrack ? "" : (music.asset_id ?? "")}
            onChange={(e) => onUpdate({ asset_id: e.target.value ? Number(e.target.value) : null })}
          >
            <option value="">Select a track…</option>
            {tracks.map((item) => (
              <option key={item.id} value={item.id}>{item.name}</option>
            ))}
          </select>
          {missingTrack && (
            <p className="text-[11px] text-warn mt-1">
              The selected file was deleted from the media library — pick another one.
            </p>
          )}
        </div>
      )}
      {music.mode !== "off" && (
        <div>
          <div className="flex items-center justify-between">
            <label htmlFor="yt-enhance-music-volume" className="label mb-0">Volume</label>
            <span className="text-xs font-semibold text-text-primary tabular-nums">{music.volume}%</span>
          </div>
          <input
            id="yt-enhance-music-volume"
            type="range"
            min={0}
            max={40}
            value={music.volume}
            onChange={(e) => onUpdate({ volume: Number(e.target.value) })}
            className="w-full accent-pri mt-1"
          />
        </div>
      )}
    </>
  );
}

function MusicSection({
  music,
  tracks,
  loaded,
  onUpdate,
}: {
  music: YtClipEnhance["music"];
  tracks: MediaLibraryItem[];
  loaded: boolean;
  onUpdate: (patch: Partial<YtClipEnhance["music"]>) => void;
}) {
  const noTracks = tracks.length === 0;
  return (
    <div className="space-y-3 rounded-lg border border-hairline p-3.5">
      <div>
        <p className="text-sm font-medium text-text-primary">Background music</p>
        <RadioGroup
          name="yt-enhance-music-mode"
          value={music.mode}
          options={[
            { value: "off", label: "Off" },
            { value: "random", label: "Random from library" },
            { value: "track", label: "Specific track", disabled: noTracks },
          ]}
          onChange={(mode) => {
            const nextAssetId =
              mode === "track"
                ? hasAsset(tracks, music.asset_id)
                  ? music.asset_id
                  : (tracks[0]?.id ?? null)
                : null;
            onUpdate({ mode, asset_id: nextAssetId });
          }}
        />
        {noTracks && <p className="text-[11px] text-text-secondary mt-1">Upload music in Media library</p>}
      </div>
      <MusicControls music={music} tracks={tracks} loaded={loaded} onUpdate={onUpdate} />
    </div>
  );
}

function OverlaySection({
  overlay,
  overlays,
  loaded,
  onUpdate,
}: {
  overlay: YtClipEnhance["overlay"];
  overlays: MediaLibraryItem[];
  loaded: boolean;
  onUpdate: (patch: Partial<YtClipEnhance["overlay"]>) => void;
}) {
  const missingOverlay = loaded && overlay.asset_id !== null && !hasAsset(overlays, overlay.asset_id);
  return (
    <div className="space-y-3 rounded-lg border border-hairline p-3.5">
      <div>
        <label htmlFor="yt-enhance-overlay" className="label">Green-screen overlay</label>
        <select
          id="yt-enhance-overlay"
          className="input w-full"
          value={missingOverlay ? "" : (overlay.asset_id ?? "")}
          onChange={(e) => onUpdate({ asset_id: e.target.value ? Number(e.target.value) : null })}
        >
          <option value="">None</option>
          {overlays.map((item) => (
            <option key={item.id} value={item.id}>{item.name}</option>
          ))}
        </select>
        {missingOverlay && (
          <p className="text-[11px] text-warn mt-1">
            The selected file was deleted from the media library — pick another one.
          </p>
        )}
      </div>
      {overlay.asset_id !== null && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-1">
          <div>
            <span className="label">Position</span>
            <RadioGroup
              name="yt-enhance-overlay-position"
              value={overlay.position}
              options={[{ value: "full", label: "Full" }, { value: "top", label: "Top" }, { value: "bottom", label: "Bottom" }]}
              onChange={(position) => onUpdate({ position })}
            />
          </div>
          <div>
            <span className="label">Timing</span>
            <RadioGroup
              name="yt-enhance-overlay-timing"
              value={overlay.timing}
              options={[{ value: "start", label: "Start" }, { value: "end", label: "End" }, { value: "loop", label: "Loop" }]}
              onChange={(timing) => onUpdate({ timing })}
            />
          </div>
        </div>
      )}
    </div>
  );
}

/** Per-fanpage Mode 7 enhancements: voice-over, background music, glitch and overlay. */
export function YtClipEnhanceCard({ value, onChange }: Props) {
  const { options, musicItems, overlayItems, loaded, loadError } = useEnhanceData();
  const current = mergeEnhance(value);

  return (
    <div className="border-t border-hairline pt-4 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <p className="text-xs font-semibold text-text-secondary uppercase tracking-wide">Clip enhancements</p>
          <p className="text-[11px] text-text-secondary mt-0.5">
            Optional AI voice-over, background music, glitch transitions and green-screen overlays.
          </p>
        </div>
        <Link href="/media-library" className="text-xs font-medium text-pri hover:underline inline-flex items-center gap-1">
          <Icon icon="solar:music-library-2-bold-duotone" width={15} />
          Manage media library
        </Link>
      </div>

      {loadError && (
        <div role="alert" className="rounded-lg border border-bad/30 bg-bad-soft px-3 py-2 text-xs text-bad">
          {loadError}
        </div>
      )}

      <div className="space-y-3">
        <VoiceoverSection
          voiceover={current.voiceover}
          options={options}
          onUpdate={(patch) => onChange({ ...current, voiceover: { ...current.voiceover, ...patch } })}
        />
        <MusicSection
          music={current.music}
          tracks={musicItems}
          loaded={loaded}
          onUpdate={(patch) => onChange({ ...current, music: { ...current.music, ...patch } })}
        />
        <div className="rounded-lg border border-hairline p-3.5">
          <p className="text-sm font-medium text-text-primary">Glitch effect</p>
          <RadioGroup
            name="yt-enhance-glitch"
            value={current.glitch}
            options={[{ value: "off", label: "Off" }, { value: "cuts", label: "At shot cuts" }, { value: "intro", label: "Intro only" }]}
            onChange={(glitch) => onChange({ ...current, glitch })}
          />
        </div>
        <OverlaySection
          overlay={current.overlay}
          overlays={overlayItems}
          loaded={loaded}
          onUpdate={(patch) => onChange({ ...current, overlay: { ...current.overlay, ...patch } })}
        />
      </div>
    </div>
  );
}
