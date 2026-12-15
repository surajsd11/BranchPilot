import { useEffect, useRef } from "react";
import { useViewport } from "../lib/useViewport";

// An ambient field of small drifting dots, each leaving a short
// comet-like streak -- ~140 particles moving along a smooth, organic
// flow (layered sines of position+time stand in for real curl noise,
// which would mean a new dependency for this one effect) with a gentle
// pull toward the cursor within a soft radius, not a rigid 1:1 follow.
// Canvas, not per-particle DOM nodes -- at this count that's both
// smoother and cheaper than animating 140 React-managed elements.
//
// Deliberately a full `clearRect` every frame rather than the more
// common "paint a low-alpha rect instead of clearing" trail trick: this
// canvas sits on top of LoginScreen's own `.bg-grid` + blurred-orb
// layers, and that trick would slowly composite into a near-opaque
// wash that hides them. The streak look comes entirely from drawing a
// short line per particle (previous position -> current), scaled by
// its own speed, which stays fully transparent between frames.
const PARTICLE_COUNT = 140;
const CURSOR_RADIUS = 260;
const CURSOR_PULL = 0.3;

interface Particle {
  x: number;
  y: number;
  size: number;
  opacity: number;
  speed: number;
  phase: number;
}

export function ParticleField() {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const { isDesktop } = useViewport();

  useEffect(() => {
    if (!isDesktop) return;
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx) return;

    let width = canvas.parentElement?.clientWidth ?? window.innerWidth;
    let height = canvas.parentElement?.clientHeight ?? window.innerHeight;
    canvas.width = width;
    canvas.height = height;

    const particles: Particle[] = Array.from({ length: PARTICLE_COUNT }, () => ({
      x: Math.random() * width,
      y: Math.random() * height,
      size: Math.random() * 1.6 + 0.6,
      opacity: Math.random() * 0.5 + 0.15,
      speed: Math.random() * 0.5 + 0.2,
      phase: Math.random() * Math.PI * 2,
    }));

    // Starts centered rather than at (0,0) -- an unmoved cursor
    // shouldn't visibly tug every particle toward a screen corner
    // before the visitor's mouse has done anything.
    let mouseX = width / 2;
    let mouseY = height / 2;
    function handlePointerMove(e: PointerEvent) {
      const rect = canvas!.getBoundingClientRect();
      mouseX = e.clientX - rect.left;
      mouseY = e.clientY - rect.top;
    }
    window.addEventListener("pointermove", handlePointerMove);

    function handleResize() {
      width = canvas!.parentElement?.clientWidth ?? window.innerWidth;
      height = canvas!.parentElement?.clientHeight ?? window.innerHeight;
      canvas!.width = width;
      canvas!.height = height;
    }
    window.addEventListener("resize", handleResize);

    let raf = 0;
    let t = 0;

    function tick() {
      t += 1;
      ctx!.clearRect(0, 0, width, height);

      for (const p of particles) {
        const angle =
          Math.sin(p.x * 0.0025 + t * 0.006 + p.phase) * Math.PI +
          Math.cos(p.y * 0.0025 - t * 0.004 + p.phase) * Math.PI;

        const dx = mouseX - p.x;
        const dy = mouseY - p.y;
        const dist = Math.hypot(dx, dy);
        const pull = dist > 1 && dist < CURSOR_RADIUS ? (1 - dist / CURSOR_RADIUS) * CURSOR_PULL : 0;

        const vx = Math.cos(angle) * p.speed + (pull ? (dx / dist) * pull : 0);
        const vy = Math.sin(angle) * p.speed + (pull ? (dy / dist) * pull : 0);

        const prevX = p.x;
        const prevY = p.y;
        p.x += vx;
        p.y += vy;

        // Wrap at the edges so the field stays populated -- and skip
        // drawing the connecting segment on the wrap frame itself, or
        // it'd draw one long streak clear across the canvas.
        let wrapped = false;
        if (p.x < -20) {
          p.x = width + 20;
          wrapped = true;
        } else if (p.x > width + 20) {
          p.x = -20;
          wrapped = true;
        }
        if (p.y < -20) {
          p.y = height + 20;
          wrapped = true;
        } else if (p.y > height + 20) {
          p.y = -20;
          wrapped = true;
        }
        if (wrapped) continue;

        ctx!.strokeStyle = `rgba(147, 197, 253, ${p.opacity})`;
        ctx!.lineWidth = p.size;
        ctx!.lineCap = "round";
        ctx!.beginPath();
        ctx!.moveTo(prevX, prevY);
        ctx!.lineTo(p.x, p.y);
        ctx!.stroke();
      }

      raf = requestAnimationFrame(tick);
    }
    raf = requestAnimationFrame(tick);

    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("pointermove", handlePointerMove);
      window.removeEventListener("resize", handleResize);
    };
  }, [isDesktop]);

  if (!isDesktop) return null;

  return <canvas ref={canvasRef} className="pointer-events-none absolute inset-0" />;
}
