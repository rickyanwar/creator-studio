"use client";

import { useEffect, useRef, useState } from "react";
import { Icon } from "@iconify/react";
import useSWR from "swr";
import useSWRImmutable from "swr/immutable";
import type { FanpageDetail, AiVideoTemplate, TtsVoice, AiVideoEngines } from "@/lib/types";
import { listTtsVoices, previewAiVideoOverlay, getAiVideoEngines, putAiVideoEngines } from "@/lib/api";
import { LockedField, isLocked } from "@/components/brand/group-share/laneLock";

type Props = {
  form: Partial<FanpageDetail>;
  set: (key: string, value: unknown) => void;
  templates?: AiVideoTemplate[];
  onNavigateTab?: (tab: string) => void;
  /** Group Share lane: fields owned by the brand page, shown read-only. */
  lockedFields?: readonly string[];
};

export function AiVideoSection({ form, set, templates = [], onNavigateTab, lockedFields }: Props) {
  const { data: voices = [] } = useSWRImmutable("ai-video-tts-voices", () =>
    listTtsVoices().then((r) => r.data as TtsVoice[])
  );
  const { data: engines, mutate: mutateEngines } = useSWR(
    form.id ? ["ai-video-engines", form.id] : null,
    () => (form.id ? getAiVideoEngines(form.id) : null)
  );
  const [engineValues, setEngineValues] = useState<AiVideoEngines | null>(null);
  useEffect(() => {
    if (engines) setEngineValues(engines);
  }, [engines]);
  const enabled = !!form.ai_video_enabled;
  const selectedTemplates: string[] = form.ai_video_templates ?? (form.ai_video_template ? [form.ai_video_template] : []);
  const firstKey = selectedTemplates[0] ?? form.ai_video_template;
  const template = templates.find((item) => item.key === firstKey);
  const clips = form.ai_video_clips ?? template?.default_clips ?? 2;
  const secs = template?.clip_seconds ?? 10;
  const credits = template?.credits_per_clip ?? 15;

  const selectedTemplateObjs = selectedTemplates
    .map((key) => templates.find((t) => t.key === key))
    .filter((t): t is AiVideoTemplate => Boolean(t));
  const unionOptions = Array.from(
    new Set(selectedTemplateObjs.flatMap((t) => t.clip_options ?? []))
  ).sort((a, b) => a - b);
  const narrationTemplates = selectedTemplateObjs.filter((t) => Math.max(...t.clip_options) >= 2);
  const clipOptions = unionOptions.length > 0 ? unionOptions : (template?.clip_options ?? [2, 3]);
  const maxClips = clips;
  const minClips = form.ai_video_clips_min ?? maxClips;
  const loS = form.ai_video_seconds_min ?? minClips * secs;
  const hiS = form.ai_video_seconds_max ?? maxClips * secs;
  const clipsFor = (s: number) => Math.max(1, Math.ceil(s / secs));
  const MIN_PER_CLIP = 3; // measured: about 3 minutes of Flow time per 10-second clip
  const templateMaxS = Math.max(...clipOptions) * secs;
  const daily = form.ai_video_daily_count ?? 1;
  const qcAttempts = form.ai_video_clip_qc_max_attempts ?? 4;

  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [savingField, setSavingField] = useState<"check_engine" | "prompt_engine" | null>(null);
  const [engineSaveStatus, setEngineSaveStatus] = useState<"idle" | "saving" | "saved" | "error">("idle");
  const engineSaveTimerRef = useRef<NodeJS.Timeout | null>(null);
  const voiceAudio = useRef<HTMLAudioElement | null>(null);
  const [playingVoice, setPlayingVoice] = useState<string | null>(null);
  const [voicePreviewError, setVoicePreviewError] = useState<string | null>(null);
  const language = (form.caption_language ?? "en").trim().toLowerCase();
  const voiceLocale = language.startsWith("id") ? "id-ID" : language.startsWith("fr") ? "fr-FR" : "en-US";

  useEffect(() => () => {
    if (voiceAudio.current) {
      voiceAudio.current.onended = null;
      voiceAudio.current.onerror = null;
      voiceAudio.current.pause();
    }
    if (engineSaveTimerRef.current) clearTimeout(engineSaveTimerRef.current);
  }, []);

  const handleEngineChange = async (field: "check_engine" | "prompt_engine", value: string) => {
    if (!form.id) return;
    setSavingField(field);
    setEngineSaveStatus("saving");
    const next: AiVideoEngines = {
      check_engine: engineValues?.check_engine ?? "antigravity",
      prompt_engine: engineValues?.prompt_engine ?? "chatgpt_codex",
      [field]: value,
    } as AiVideoEngines;
    setEngineValues(next);
    try {
      await putAiVideoEngines(form.id, next);
      await mutateEngines(next, false);
      setEngineSaveStatus("saved");
      if (engineSaveTimerRef.current) clearTimeout(engineSaveTimerRef.current);
      engineSaveTimerRef.current = setTimeout(() => {
        setEngineSaveStatus("idle");
        setSavingField(null);
      }, 2500);
    } catch {
      setEngineValues(engines ?? null);
      setEngineSaveStatus("error");
    }
  };

  const renderEngineStatus = (field: "check_engine" | "prompt_engine") => {
    if (savingField !== field) return null;
    if (engineSaveStatus === "saving") {
      return <span className="text-[11px] text-text-secondary">Saving…</span>;
    }
    if (engineSaveStatus === "saved") {
      return <span className="text-[11px] text-pri-text font-medium">Saved</span>;
    }
    if (engineSaveStatus === "error") {
      return <span className="text-[11px] text-red-500 font-medium">Could not save</span>;
    }
    return null;
  };

  const previewVoice = (key: string, voice: string) => {
    const audio = voiceAudio.current ?? (voiceAudio.current = new Audio());
    audio.pause();
    audio.currentTime = 0;
    setVoicePreviewError(null);
    if (playingVoice === key) {
      setPlayingVoice(null);
      return;
    }
    const src = `/voice-samples/${voiceLocale}-${encodeURIComponent(voice)}.mp3`;
    audio.src = src;
    audio.onended = () => setPlayingVoice(null);
    const unavailable = () => {
      setPlayingVoice(null);
      setVoicePreviewError(key);
    };
    audio.onerror = unavailable;
    setPlayingVoice(key);
    void audio.play().catch((error) => {
      if (audio.getAttribute("src") === src && error.name !== "AbortError") unavailable();
    });
  };

  const preview = async () => {
    if (!form.id) return;
    setPreviewing(true);
    try {
      const response = await previewAiVideoOverlay(form.id, {
        ai_video_logo_enabled: form.ai_video_logo_enabled ?? true,
        ai_video_logo_size_pct: form.ai_video_logo_size_pct ?? 14,
        ai_video_logo_position: form.ai_video_logo_position ?? "top_right",
        ai_video_logo_margin_pct: form.ai_video_logo_margin_pct ?? 3,
        ai_video_captions_enabled: form.ai_video_captions_enabled ?? true,
        ai_video_caption_size: form.ai_video_caption_size ?? 76,
        ai_video_caption_bottom_pct: form.ai_video_caption_bottom_pct ?? 29,
        ai_video_caption_highlight: form.ai_video_caption_highlight ?? "#FFE500",
      });
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      setPreviewUrl(URL.createObjectURL(response.data));
    } catch {
      alert("Preview overlay failed.");
    } finally {
      setPreviewing(false);
    }
  };

  const toggleTemplate = (key: string) => {
    let next: string[];
    if (selectedTemplates.includes(key)) {
      if (enabled && selectedTemplates.length <= 1) {
        return;
      }
      next = selectedTemplates.filter((k) => k !== key);
    } else {
      next = [...selectedTemplates, key];
    }
    set("ai_video_templates", next);
    set("ai_video_template", next[0] || null);
  };

  return (
    <section className="card space-y-5">
      <div className="flex items-center justify-between gap-4">
        <div>
          <h2 className="text-base font-semibold text-text-primary">AI video</h2>
          <p className="text-xs text-text-secondary mt-0.5">
            Generate original short videos with Google Flow and publish them as Reels.
          </p>
        </div>
        <button
          type="button"
          onClick={() => {
            const nextEnabled = !enabled;
            set("ai_video_enabled", nextEnabled);
            if (nextEnabled && selectedTemplates.length === 0 && templates.length > 0) {
              const defaultKey = templates[0].key;
              set("ai_video_templates", [defaultKey]);
              set("ai_video_template", defaultKey);
            }
          }}
          className={`relative w-11 h-6 rounded-full transition-colors shrink-0 ${enabled ? "bg-pri" : "bg-line"}`}
          aria-label="Toggle AI video"
        >
          <span className={`absolute top-0.5 left-0.5 w-5 h-5 rounded-full bg-white transition-transform ${enabled ? "translate-x-5" : ""}`} />
        </button>
      </div>
      {enabled && (
        <div className="space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div>
              <label className="label">Videos per day</label>
              <input type="number" min={0} max={10} className="input w-full" value={form.ai_video_daily_count ?? 1} onChange={(e) => set("ai_video_daily_count", Number(e.target.value))} />
            </div>
            <div>
              <label className="label">Minimum idea score</label>
              <input type="number" min={0} max={100} className="input w-full" placeholder="Empty = never auto-approve" value={form.ai_video_min_score ?? ""} onChange={(e) => set("ai_video_min_score", e.target.value === "" ? null : Number(e.target.value))} />
              <p className="text-[11px] text-text-secondary mt-1">Used only for automatic approval of Hermes ideas.</p>
            </div>
            <div className="sm:col-span-2 flex items-center justify-between p-3 rounded-lg border border-hairline">
              <div>
                <label htmlFor="qa-ai-video" className="text-xs font-medium text-text-primary cursor-pointer">
                  Check finished videos
                </label>
                <p className="text-[11px] text-text-secondary mt-0.5">
                  On: each finished video is checked by vision QC (logic, logos, the right subject) before it is posted. Off: videos are posted after the technical check only.
                </p>
              </div>
              <input
                id="qa-ai-video"
                type="checkbox"
                className="w-4 h-4 rounded accent-pri shrink-0 cursor-pointer ml-3"
                checked={(form.qa_ai_video_enabled as boolean) ?? true}
                onChange={(e) => set("qa_ai_video_enabled", e.target.checked)}
              />
            </div>
            <div className="sm:col-span-2 flex items-center justify-between p-3 rounded-lg border border-hairline">
              <div>
                <label htmlFor="prompt-polish-ai-video" className="text-xs font-medium text-text-primary cursor-pointer">
                  Prompt polish
                </label>
                <p className="text-[11px] text-text-secondary mt-0.5">
                  Rewrites every clip prompt before the video is made (logic, continuity, same voice and sound). ChatGPT first, then Codex, then Gemini Argon when both are resting.
                  {" "}On: videos wait until the prompts are polished. Off: the template prompts are used as they are.
                </p>
              </div>
              <input
                id="prompt-polish-ai-video"
                type="checkbox"
                className="w-4 h-4 rounded accent-pri shrink-0 cursor-pointer ml-3"
                checked={(form.ai_video_prompt_polish_enabled as boolean) ?? false}
                onChange={(e) => set("ai_video_prompt_polish_enabled", e.target.checked)}
              />
            </div>
            <div className="sm:col-span-2 flex items-center justify-between p-3 rounded-lg border border-hairline">
              <div>
                <label htmlFor="clip-qc-ai-video" className="text-xs font-medium text-text-primary cursor-pointer">
                  Per-clip logic check
                </label>
                <p className="text-[11px] text-text-secondary mt-0.5">
                  After each clip, a vision check looks for illogical motion, shape or livery changes. A failing clip gets its prompt re-polished and is generated again within the attempt limit below. If it still fails, the best attempt is kept and the video goes to manual review.
                </p>
              </div>
              <input
                id="clip-qc-ai-video"
                type="checkbox"
                className="w-4 h-4 rounded accent-pri shrink-0 cursor-pointer ml-3"
                checked={(form.ai_video_clip_qc_enabled as boolean) ?? false}
                onChange={(e) => set("ai_video_clip_qc_enabled", e.target.checked)}
              />
            </div>
            {form.ai_video_clip_qc_enabled && (
              <div className="sm:col-span-2">
                <label htmlFor="clip-qc-attempts-ai-video" className="label">Maximum QC attempts per clip</label>
                <select
                  id="clip-qc-attempts-ai-video"
                  className="input w-full sm:w-64"
                  value={qcAttempts}
                  onChange={(e) => set("ai_video_clip_qc_max_attempts", Number(e.target.value))}
                >
                  {Array.from({ length: 10 }, (_, index) => index + 1).map((count) => (
                    <option key={count} value={count}>{count} {count === 1 ? "attempt" : "attempts"}</option>
                  ))}
                </select>
                <p className="text-[11px] text-text-secondary mt-1">
                  Includes the first generation: {qcAttempts - 1} {qcAttempts === 2 ? "retry" : "retries"}, up to {(qcAttempts - 1) * credits} {(qcAttempts - 1) * credits === 1 ? "extra credit" : "extra credits"} per clip. Applies when the next video starts; running videos keep their saved limit.
                </p>
              </div>
            )}
            <div className="sm:col-span-2 space-y-2">
              <h3 className="label">AI engines</h3>
              {!form.id ? (
                <p className="text-[11px] text-text-secondary">Save the brand first to choose engines.</p>
              ) : (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                  <div>
                    <label htmlFor="clip-check-engine-ai-video" className="label">Clip check engine</label>
                    <div className="flex items-center gap-2 flex-wrap">
                      <select
                        id="clip-check-engine-ai-video"
                        className="input w-full sm:w-64"
                        value={engineValues?.check_engine ?? "antigravity"}
                        onChange={(e) => handleEngineChange("check_engine", e.target.value)}
                      >
                        <option value="antigravity">Antigravity (Gemini Flash)</option>
                        <option value="codex">Codex (GPT)</option>
                      </select>
                      {renderEngineStatus("check_engine")}
                    </div>
                    <p className="text-[11px] text-text-secondary mt-1">
                      Looks at the frames of every clip. If this engine is blocked or out of quota, the other one checks the clip.
                    </p>
                  </div>
                  <div>
                    <label htmlFor="prompt-engine-ai-video" className="label">Prompt engine</label>
                    <div className="flex items-center gap-2 flex-wrap">
                      <select
                        id="prompt-engine-ai-video"
                        className="input w-full sm:w-64"
                        value={engineValues?.prompt_engine ?? "chatgpt_codex"}
                        onChange={(e) => handleEngineChange("prompt_engine", e.target.value)}
                      >
                        <option value="antigravity">Antigravity (Gemini Flash)</option>
                        <option value="chatgpt_codex">ChatGPT CLI, then Codex</option>
                        <option value="codex_chatgpt">Codex, then ChatGPT CLI</option>
                      </select>
                      {renderEngineStatus("prompt_engine")}
                    </div>
                    <p className="text-[11px] text-text-secondary mt-1">
                      Writes the clip prompts and rewrites a prompt after a failed check. Argon is always the last fallback.
                    </p>
                  </div>
                </div>
              )}
            </div>
            <div className="sm:col-span-2">
              <label className="label">Allowed Video Templates</label>
              <p className="text-[11px] text-text-secondary mb-2">
                Select which templates are allowed for this fanpage. At least 1 must be checked when AI video is enabled.
              </p>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 p-3 rounded-lg border border-hairline bg-surface-raised">
                {templates.map((item) => {
                  const isChecked = selectedTemplates.includes(item.key);
                  return (
                    <label
                      key={item.key}
                      className="flex items-start gap-2.5 p-2 rounded cursor-pointer hover:bg-surface-hover"
                    >
                      <input
                        type="checkbox"
                        checked={isChecked}
                        onChange={() => toggleTemplate(item.key)}
                        className="accent-pri mt-0.5"
                      />
                      <div className="text-xs">
                        <div className="font-medium text-text-primary">{item.name}</div>
                        <div className="text-text-secondary text-[11px]">
                          {item.niches.length > 0 ? item.niches.join(", ") : "All niches"}
                        </div>
                      </div>
                    </label>
                  );
                })}
              </div>
            </div>
            {narrationTemplates.length > 0 && (
              <div className="sm:col-span-2 space-y-2">
                <h3 className="label">Narrator per template</h3>
                <div className="space-y-3 p-3 rounded-lg border border-hairline bg-surface-raised">
                  {narrationTemplates.map((item) => {
                    const narration = form.ai_video_narration?.[item.key];
                    const sampleVoice = narration?.voice || item.tts_auto_voice;
                    return (
                      <fieldset key={item.key} className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                        <legend className="text-xs font-medium text-text-primary mb-2">{item.name}</legend>
                        <div>
                          <label htmlFor={`narrator-${item.key}`} className="label">Narrator</label>
                          <select
                            id={`narrator-${item.key}`}
                            className="input w-full"
                            value={narration?.engine === "tts" && narration?.bed === "asmr" ? "tts_asmr" : (narration?.engine ?? "flow")}
                            onChange={(e) => set("ai_video_narration", {
                              ...form.ai_video_narration,
                              [item.key]: e.target.value === "tts_asmr"
                                ? { engine: "tts", voice: null, bed: "asmr" }
                                : { engine: e.target.value, voice: null },
                            })}
                          >
                            <option value="flow">Flow voice (default)</option>
                            <option value="tts">Google TTS</option>
                            <option value="tts_asmr">Google TTS + ASMR</option>
                            <option value="asmr">ASMR + on-screen text</option>
                          </select>
                        </div>
                        {narration?.engine === "tts" && (
                          <div>
                            <label htmlFor={`tts-voice-${item.key}`} className="label">Voice</label>
                            <div className="flex items-center gap-2">
                            <select
                              id={`tts-voice-${item.key}`}
                              className="input w-full min-w-0"
                              value={narration.voice ?? ""}
                              onChange={(e) => set("ai_video_narration", {
                                ...form.ai_video_narration,
                                [item.key]: { engine: "tts", voice: e.target.value || null, ...(narration?.bed === "asmr" ? { bed: "asmr" } : {}) },
                              })}
                            >
                              <option value="">{item.tts_auto_voice ? `Auto (${item.tts_auto_voice})` : "Auto (matches the template narrator)"}</option>
                              {voices.map((voice) => (
                                <option key={voice.name} value={voice.name}>{voice.name} — {voice.gender}, {voice.label}</option>
                              ))}
                            </select>
                            <button
                              type="button"
                              className="btn-ghost text-xs inline-flex items-center gap-1 shrink-0"
                              aria-label={playingVoice === item.key ? "Stop voice preview" : "Preview voice"}
                              disabled={!sampleVoice}
                              onClick={() => sampleVoice && previewVoice(item.key, sampleVoice)}
                            >
                              {playingVoice === item.key ? "■ Stop" : <><Icon icon="solar:play-bold" aria-hidden="true" /> Preview</>}
                            </button>
                            </div>
                            {voicePreviewError === item.key && <p role="status" className="text-[11px] text-text2 mt-1">Preview not available</p>}
                            <p className="text-[11px] text-text2 mt-1">
                              Preview = Google&apos;s sample of this voice (no AI call). Your videos use the same voice with a documentary reading style.
                            </p>
                          </div>
                        )}
                      </fieldset>
                    );
                  })}
                </div>
                <p className="text-[11px] text-text-secondary">
                  Google TTS: Flow makes only sound effects and music; the narrator is added after the video is made. Google TTS + ASMR: Flow makes only crisp mechanism sounds (no music) and the narrator is added after the video is made. ASMR + on-screen text: Flow makes only crisp mechanism sounds (no music, no voices) and the narration is shown as text. Both only for videos longer than 10 seconds.
                </p>
              </div>
            )}
            <div>
              <label className="label">Shortest video (seconds)</label>
              <input
                type="number"
                min={4}
                step={1}
                className="input w-full"
                value={form.ai_video_seconds_min === null ? "" : (form.ai_video_seconds_min ?? minClips * secs)}
                onChange={(e) => {
                  const v = e.target.value === "" ? null : Number(e.target.value);
                  set("ai_video_seconds_min", v);
                  if (v !== null && hiS !== null && v > hiS) {
                    set("ai_video_seconds_max", v);
                  }
                }}
              />
            </div>
            <div>
              <label className="label">Longest video (seconds)</label>
              <input
                type="number"
                min={4}
                step={1}
                className="input w-full"
                value={form.ai_video_seconds_max === null ? "" : (form.ai_video_seconds_max ?? maxClips * secs)}
                onChange={(e) => {
                  const v = e.target.value === "" ? null : Number(e.target.value);
                  set("ai_video_seconds_max", v);
                  if (v !== null && loS !== null && v < loS) {
                    set("ai_video_seconds_min", v);
                  }
                }}
              />
            </div>
            <div>
              <label className="label">Max credits per video</label>
              <input
                type="number"
                min={0}
                className="input w-full"
                placeholder="No limit"
                value={form.ai_video_max_credits_per_video ?? ""}
                onChange={(e) => set("ai_video_max_credits_per_video", e.target.value === "" ? null : Number(e.target.value))}
              />
            </div>
            <div>
              <label className="label">Max credits per day</label>
              <input
                type="number"
                min={0}
                className="input w-full"
                placeholder="No limit"
                value={form.ai_video_max_credits_per_day ?? ""}
                onChange={(e) => set("ai_video_max_credits_per_day", e.target.value === "" ? null : Number(e.target.value))}
              />
            </div>
            <div className="sm:col-span-2 space-y-1">
              <p className="text-[11px] text-text-secondary">
                Estimate per video: {clipsFor(loS) * credits}–{clipsFor(hiS) * credits} credits, about {clipsFor(loS) * MIN_PER_CLIP}–{clipsFor(hiS) * MIN_PER_CLIP} minutes to generate. At {daily} videos a day: up to {daily * clipsFor(hiS) * credits} credits a day.
              </p>
              {hiS > templateMaxS && (
                <p className="text-[11px] text-warning-main">
                  The selected template makes at most {templateMaxS} seconds today; longer videos come with the long-video update.
                </p>
              )}
              <p className="text-[11px] text-text-secondary">
                If an idea needs more credits than allowed, its video is made shorter; when the daily limit is reached, the next video waits for tomorrow.
              </p>
            </div>
            <div>
              <label className="label">Narrator voice</label>
              <select className="input w-full" value={form.ai_video_narrator ?? ""} onChange={(e) => set("ai_video_narrator", e.target.value || null)}>
                <option value="">Auto (by timezone)</option>
                <option value="EN-DOC">British documentary (deep, warm)</option>
                <option value="EN-PADDOCK">British paddock commentator</option>
                <option value="EN-AUSSIE-ENG">Australian race engineer</option>
                <option value="EN-SCOT">Scottish old mechanic</option>
                <option value="EN-JOURNO-F">Northern English female journalist</option>
                <option value="EN-US-ENG">American race engineer</option>
              </select>
            </div>
            <div>
              <label className="label">Title length (characters)</label>
              <input
                type="number"
                min={20}
                max={5000}
                className="input w-full"
                value={form.ai_video_title_max_chars ?? 100}
                onChange={(e) => set("ai_video_title_max_chars", Number(e.target.value))}
              />
            </div>
            <div>
              <label className="label">Description length (characters)</label>
              <input
                type="number"
                min={20}
                max={5000}
                className="input w-full"
                value={form.ai_video_description_max_chars ?? 600}
                onChange={(e) => set("ai_video_description_max_chars", Number(e.target.value))}
              />
            </div>
          </div>
          <p className="text-xs text-text-secondary italic">
            Caption follows Global settings
          </p>
          <div className="border-t border-hairline pt-4 space-y-4">
            <div className="flex items-center justify-between">
              <div>
                <h3 className="text-sm font-semibold text-text-primary">Logo & captions</h3>
                <p className="text-xs text-text-secondary">Brand every generated video before it enters the publish queue.</p>
              </div>
              <button
                type="button"
                className="btn-secondary text-xs"
                onClick={preview}
                disabled={previewing}
              >
                {previewing ? "Rendering…" : "Preview"}
              </button>
            </div>
            {onNavigateTab && (
              <div>
                <button
                  type="button"
                  onClick={() => onNavigateTab("design")}
                  className="text-xs text-pri hover:underline text-left inline-flex items-center gap-1"
                >
                  Logo: configure in Design › Brand logo →
                </button>
              </div>
            )}
            <LockedField locked={isLocked(lockedFields, "ai_video_logo_enabled", "ai_video_logo_size_pct", "ai_video_logo_position", "ai_video_logo_margin_pct", "ai_video_captions_enabled", "ai_video_caption_size", "ai_video_caption_bottom_pct", "ai_video_caption_highlight")}>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <label className="flex items-center gap-2 text-sm text-text-primary">
                <input
                  type="checkbox"
                  checked={form.ai_video_logo_enabled ?? true}
                  onChange={(e) => set("ai_video_logo_enabled", e.target.checked)}
                  className="rounded border-hairline accent-pri"
                /> Logo overlay
              </label>
              <label className="flex items-center gap-3 text-sm text-text-primary">Size
                <input
                  type="range"
                  min={5}
                  max={30}
                  value={form.ai_video_logo_size_pct ?? 14}
                  onChange={(e) => set("ai_video_logo_size_pct", Number(e.target.value))}
                  className="accent-pri"
                />
                <span className="tabular-nums text-xs text-text-secondary">{form.ai_video_logo_size_pct ?? 14}%</span>
              </label>
              <label className="text-sm text-text-primary">Position
                <select
                  className="input w-full mt-1"
                  value={form.ai_video_logo_position ?? "top_right"}
                  onChange={(e) => set("ai_video_logo_position", e.target.value)}
                >
                  <option value="top_right">Top right</option>
                  <option value="top_left">Top left</option>
                  <option value="bottom_right">Bottom right</option>
                  <option value="bottom_left">Bottom left</option>
                </select>
              </label>
              <label className="flex items-center gap-3 text-sm text-text-primary">Margin
                <input
                  type="range"
                  min={0}
                  max={10}
                  value={form.ai_video_logo_margin_pct ?? 3}
                  onChange={(e) => set("ai_video_logo_margin_pct", Number(e.target.value))}
                  className="accent-pri"
                />
                <span className="tabular-nums text-xs text-text-secondary">{form.ai_video_logo_margin_pct ?? 3}%</span>
              </label>
              <label className="flex items-center gap-2 text-sm text-text-primary">
                <input
                  type="checkbox"
                  checked={form.ai_video_captions_enabled ?? true}
                  onChange={(e) => set("ai_video_captions_enabled", e.target.checked)}
                  className="rounded border-hairline accent-pri"
                /> Burn spoken captions into the video
              </label>
              <label className="flex items-center gap-3 text-sm text-text-primary">Caption size
                <input
                  type="range"
                  min={40}
                  max={140}
                  value={form.ai_video_caption_size ?? 76}
                  onChange={(e) => set("ai_video_caption_size", Number(e.target.value))}
                  className="accent-pri"
                />
                <span className="tabular-nums text-xs text-text-secondary">{form.ai_video_caption_size ?? 76}px</span>
              </label>
              <label className="flex items-center gap-3 text-sm text-text-primary">Vertical position
                <input
                  type="range"
                  min={5}
                  max={70}
                  value={form.ai_video_caption_bottom_pct ?? 29}
                  onChange={(e) => set("ai_video_caption_bottom_pct", Number(e.target.value))}
                  className="accent-pri"
                />
                <span className="tabular-nums text-xs text-text-secondary">{form.ai_video_caption_bottom_pct ?? 29}%</span>
              </label>
              <label className="text-sm text-text-primary">Highlight colour
                <input
                  type="color"
                  className="block mt-1 h-9 w-16"
                  value={form.ai_video_caption_highlight ?? "#FFE500"}
                  onChange={(e) => set("ai_video_caption_highlight", e.target.value)}
                />
              </label>
            </div>
            </LockedField>
            {previewUrl && (
              <img
                src={previewUrl}
                alt="AI video overlay preview"
                className="w-[240px] h-[426px] object-cover rounded-lg border border-hairline"
              />
            )}
          </div>
        </div>
      )}
    </section>
  );
}
