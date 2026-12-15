// The desktop editor's open-file tabs.
//
// A plain `overflow-x-auto` strip only scrolls with a horizontal gesture
// (a trackpad swipe, Shift+wheel on some systems); an ordinary mouse wheel
// does nothing, and a newly opened tab can land off-screen with no sign it
// exists. So: the wheel scrolls the strip sideways, the active tab is always
// scrolled into view, and a "…" menu lists every open tab once they overflow.
import { useEffect, useRef, useState, type ComponentType } from "react";
import { MoreHorizontal, X } from "lucide-react";

type IconFor = (name: string) => { Icon: ComponentType<{ size?: number; className?: string }>; className: string };

export function EditorTabs({
  tabs,
  activePath,
  dirtyPaths,
  iconFor,
  onSelect,
  onClose,
}: {
  tabs: string[];
  activePath: string | null;
  dirtyPaths: Set<string>;
  iconFor: IconFor;
  onSelect: (path: string) => void;
  onClose: (path: string) => void;
}) {
  const strip = useRef<HTMLDivElement>(null);
  const [overflowing, setOverflowing] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  // The strip only exists once there is a tab; effects that attach to it
  // must re-run when it appears, not just on first mount.
  const hasTabs = tabs.length > 0;

  // Vertical wheel -> horizontal scroll. Non-passive so it can stop the page
  // behind from scrolling instead; left alone when the gesture is already
  // horizontal or the strip has nowhere to go.
  useEffect(() => {
    const el = strip.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      if (el.scrollWidth <= el.clientWidth || Math.abs(e.deltaX) >= Math.abs(e.deltaY)) return;
      e.preventDefault();
      el.scrollLeft += e.deltaY;
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [hasTabs]);

  useEffect(() => {
    const el = strip.current;
    if (!el) return;
    const measure = () => setOverflowing(el.scrollWidth > el.clientWidth + 1);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [tabs.length]);

  useEffect(() => {
    if (!activePath) return;
    const tab = strip.current?.querySelector<HTMLElement>(`[data-tab="${CSS.escape(activePath)}"]`);
    tab?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [activePath, tabs.length]);

  useEffect(() => {
    if (!menuOpen) return;
    const close = () => setMenuOpen(false);
    window.addEventListener("pointerdown", close);
    return () => window.removeEventListener("pointerdown", close);
  }, [menuOpen]);

  if (tabs.length === 0) return null;
  return (
    <div className="relative flex shrink-0 items-stretch border-b border-white/[0.06] bg-black/10">
      <div ref={strip} data-testid="editor-tabs" className="flex min-w-0 flex-1 items-center overflow-x-auto [scrollbar-width:thin]">
        {tabs.map((path) => {
          const { Icon, className } = iconFor(path.split("/").pop() ?? path);
          const isActive = path === activePath;
          return (
            <div
              key={path}
              data-tab={path}
              title={path}
              onClick={() => onSelect(path)}
              onAuxClick={(e) => {
                if (e.button === 1) onClose(path);
              }}
              className={`group flex shrink-0 cursor-pointer items-center gap-1.5 border-r border-b-2 border-white/[0.06] px-3 py-1.5 text-[11.5px] ${
                isActive
                  ? "border-b-accent-to bg-black/20 text-zinc-200"
                  : "border-b-transparent text-zinc-500 hover:bg-white/[0.02] hover:text-zinc-300"
              }`}
            >
              <Icon size={11} className={className} />
              <span className="max-w-[140px] truncate">{path.split("/").pop()}</span>
              {dirtyPaths.has(path) && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent-to" />}
              <button
                aria-label={`Close ${path}`}
                onClick={(e) => {
                  e.stopPropagation();
                  onClose(path);
                }}
                className={`ml-0.5 shrink-0 rounded p-0.5 text-zinc-600 transition hover:bg-white/10 hover:text-zinc-200 ${
                  isActive ? "opacity-100" : "opacity-0 group-hover:opacity-100"
                }`}
              >
                <X size={10} />
              </button>
            </div>
          );
        })}
      </div>

      {overflowing && (
        <button
          aria-label="All open files"
          title="All open files"
          onPointerDown={(e) => e.stopPropagation()}
          onClick={() => setMenuOpen((open) => !open)}
          className="flex w-8 shrink-0 items-center justify-center border-l border-white/[0.06] text-zinc-500 hover:text-zinc-200"
        >
          <MoreHorizontal size={14} />
        </button>
      )}
      {menuOpen && (
        <div
          role="menu"
          onPointerDown={(e) => e.stopPropagation()}
          className="absolute top-full right-0 z-30 mt-1 max-h-80 w-72 overflow-y-auto rounded-lg border border-white/10 bg-[#18181c] py-1 shadow-2xl"
        >
          {tabs.map((path) => {
            const { Icon, className } = iconFor(path.split("/").pop() ?? path);
            return (
              <div
                key={path}
                role="menuitem"
                onClick={() => {
                  onSelect(path);
                  setMenuOpen(false);
                }}
                className={`group flex cursor-pointer items-center gap-2 px-3 py-1.5 text-[12px] hover:bg-white/[0.06] ${
                  path === activePath ? "text-zinc-100" : "text-zinc-400"
                }`}
              >
                <Icon size={12} className={className} />
                <span className="min-w-0 flex-1 truncate" title={path}>
                  {path}
                </span>
                <button
                  aria-label={`Close ${path}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    onClose(path);
                  }}
                  className="rounded p-0.5 text-zinc-600 opacity-0 hover:text-zinc-200 group-hover:opacity-100"
                >
                  <X size={11} />
                </button>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
