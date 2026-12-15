import { createContext, useContext, useEffect, useRef, useState } from "react";
import { apiGetBlob, resourceApiUrl } from "../api/client";

/** One cache per open attempt. Blob URLs remain owned by the rendering nodes. */
export function examImageCache() {
  const cache = new Map<string, Promise<Blob>>();
  let bytes = 0;
  const limit = 12 * 1024 * 1024;
  const read = (path: string) => {
    const hit = cache.get(path);
    if (hit) return hit;
    const task = apiGetBlob(resourceApiUrl(path)).then(blob => {
      if (bytes + blob.size > limit) cache.delete(path);
      else bytes += blob.size;
      return blob;
    }, error => { cache.delete(path); throw error; });
    cache.set(path, task);
    return task;
  };
  let warm = Promise.resolve();
  let scheduled = 0;
  function preload(path: string, cancelled: () => boolean) {
    if (scheduled >= 8 || cache.has(path)) return;
    scheduled++;
    warm = warm.then(async () => {
      if (!cancelled() && bytes < limit && !cache.has(path)) await read(path).catch(() => {});
    });
  }
  return { read, preload };
}

export const ExamImageContext = createContext<ReturnType<typeof examImageCache> | null>(null);

/** Protected images must use the authenticated API, never tokens in URLs. */
export function ResourceImage({ path, className }: { path: string; className?: string }) {
  const cache = useContext(ExamImageContext);
  const [state, setState] = useState<{ path: string; url?: string; error?: string }>({ path });
  const [attempt, setAttempt] = useState(0);
  const placeholder = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    setState({ path });
    let cancelled = false;
    let objectUrl: string | undefined;
    const load = () => void (cache && attempt === 0 ? cache.read(path) : apiGetBlob(resourceApiUrl(path)))
      .then((blob) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        setState({ path, url: objectUrl });
      })
      .catch(() => {
        if (!cancelled) setState({ path, error: "图片加载失败，请检查登录状态后重试" });
      });
    const host = placeholder.current;
    let observer: IntersectionObserver | undefined;
    let timer: number | undefined;
    if (host?.closest("[data-defer-question-images]") && typeof IntersectionObserver === "function") {
      observer = new IntersectionObserver(entries => {
        if (!cancelled && entries.some(entry => entry.isIntersecting)) {
          observer?.disconnect();
          load();
        }
      }, {rootMargin: "900px 0px"});
      observer.observe(host);
      const net = (navigator as Navigator & { connection?: { saveData?: boolean; effectiveType?: string } }).connection;
      if (cache && !attempt && !net?.saveData && !net?.effectiveType?.includes("2g")) {
        timer = window.setTimeout(() => cache.preload(path, () =>
          cancelled || document.hidden || !!host.closest("fieldset:disabled")), 900);
      }
    } else {
      load();
    }
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      observer?.disconnect();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [path, attempt, cache]);

  if (state.path === path && state.error) {
    return (
      <span
        role="status"
        className="my-2.5 block rounded-[10px] border border-[var(--or-warning)] bg-[var(--or-warning-container)] dark:border-amber-900/40 dark:bg-amber-950/30 p-2.5 text-sm text-[var(--or-on-warning)] dark:text-amber-300"
      >
        {state.error}{" "}
        <button
          type="button"
          className="font-medium underline underline-offset-2 hover:text-[var(--or-on-warning)] dark:hover:text-amber-100"
          onClick={() => setAttempt((value) => value + 1)}
        >
          重试图片
        </button>
      </span>
    );
  }

  if (state.path !== path || !state.url) {
    return <span ref={placeholder} role="status" className="my-2 block min-h-8 text-xs sm:text-sm text-[var(--or-muted)]">正在加载图片…</span>;
  }

  return (
    <img
      className={className}
      src={state.url}
      alt="题目图片"
      onError={() =>
        setState((current) => ({
          ...current,
          error: "图片无法解码，请重试或联系教师重新上传",
        }))
      }
    />
  );
}
