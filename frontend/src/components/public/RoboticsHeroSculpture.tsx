import { useEffect, useRef } from "react";
import { motion, useMotionValue, useSpring, useTransform } from "motion/react";
import { useTheme } from "../../contexts/ThemeContext";

const PARTICLES = [
  { top: "14%", left: "16%", size: 3, delay: "0s", dur: "7s" },
  { top: "28%", left: "82%", size: 2.5, delay: "1.4s", dur: "8.5s" },
  { top: "52%", left: "12%", size: 2, delay: "2.2s", dur: "6.8s" },
  { top: "68%", left: "86%", size: 3, delay: "0.7s", dur: "9s" },
  { top: "20%", left: "64%", size: 2, delay: "3.1s", dur: "7.5s" },
  { top: "78%", left: "26%", size: 2.5, delay: "1.9s", dur: "8.2s" },
];

function RoboticsHeroSculpture() {
  const { resolvedTheme } = useTheme();
  const stageRef = useRef<HTMLDivElement>(null);

  const mouseX = useMotionValue(0);
  const mouseY = useMotionValue(0);
  const smoothX = useSpring(mouseX, { stiffness: 70, damping: 20 });
  const smoothY = useSpring(mouseY, { stiffness: 70, damping: 20 });

  const rotateY = useTransform(smoothX, [-0.5, 0.5], [-4.5, 4.5]);
  const rotateX = useTransform(smoothY, [-0.5, 0.5], [3.5, -3.5]);
  const shiftX = useTransform(smoothX, [-0.5, 0.5], [-10, 10]);
  const shiftY = useTransform(smoothY, [-0.5, 0.5], [-8, 8]);

  useEffect(() => {
    const prefersReduced =
      window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
    if (prefersReduced) return;

    const handleMove = (e: PointerEvent) => {
      const w = window.innerWidth || 1280;
      const h = window.innerHeight || 800;
      mouseX.set(e.clientX / w - 0.5);
      mouseY.set(e.clientY / h - 0.5);
    };
    window.addEventListener("pointermove", handleMove, { passive: true });
    return () => window.removeEventListener("pointermove", handleMove);
  }, [mouseX, mouseY]);

  const imgSrc =
    resolvedTheme === "dark"
      ? "/images/orvex-robot-dark.jpg"
      : "/images/orvex-robot-light.jpg";

  return (
    <div ref={stageRef} className="obsidian-robot-stage">
      {/* Subtle volumetric warmth behind shoulders */}
      <div className="obsidian-robot-haze" aria-hidden="true" />

      {/* Precision industrial hairline reticle */}
      <div className="obsidian-reticle" aria-hidden="true">
        <span className="obsidian-reticle-ring outer" />
        <span className="obsidian-reticle-ring inner" />
        <span className="obsidian-reticle-axis h" />
        <span className="obsidian-reticle-axis v" />
      </div>

      {/* Restrained champagne/copper atmospheric motes */}
      <div className="obsidian-particles" aria-hidden="true">
        {PARTICLES.map((p, idx) => (
          <span
            key={idx}
            className="obsidian-particle"
            style={{
              top: p.top,
              left: p.left,
              width: p.size,
              height: p.size,
              animationDelay: p.delay,
              animationDuration: p.dur,
            }}
          />
        ))}
      </div>

      {/* Photorealistic Humanoid Robotic Sculpture with subtle depth parallax */}
      <motion.div
        className="obsidian-robot-frame"
        style={{
          rotateX,
          rotateY,
          x: shiftX,
          y: shiftY,
          transformPerspective: 1100,
        }}
        initial={{ opacity: 0, scale: 0.96, y: 18 }}
        animate={{ opacity: 1, scale: 1, y: 0 }}
        transition={{ duration: 0.9, ease: [0.22, 1, 0.36, 1] }}
      >
        <img
          src={imgSrc}
          alt="ORVEX obsidian chrome and titanium humanoid robotic sculpture"
          className="obsidian-robot-img"
          decoding="async"
        />
        <div className="obsidian-robot-vignette" aria-hidden="true" />
      </motion.div>

      {/* Understated industrial specification strip */}
      <div className="obsidian-spec-tag" aria-hidden="true">
        <span className="obsidian-spec-dot" />
        <span>ORVEX MK-IV</span>
        <span className="obsidian-spec-sep">/</span>
        <span>INDUSTRIAL INTELLIGENCE</span>
      </div>
    </div>
  );
}

export default RoboticsHeroSculpture;
