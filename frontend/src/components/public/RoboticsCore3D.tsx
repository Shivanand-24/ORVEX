import { useEffect, useRef, useState } from "react";
import * as THREE from "three";
import { useTheme } from "../../contexts/ThemeContext";
import RoboticsFallback from "./RoboticsFallback";

function isWebGLAvailable(): boolean {
  try {
    const canvas = document.createElement("canvas");
    return Boolean(
      window.WebGLRenderingContext &&
        (canvas.getContext("webgl2") || canvas.getContext("webgl"))
    );
  } catch {
    return false;
  }
}

function RoboticsCore3D() {
  const containerRef = useRef<HTMLDivElement>(null);
  const { resolvedTheme } = useTheme();
  const themeRef = useRef(resolvedTheme);
  const [fallback, setFallback] = useState(() => !isWebGLAvailable());

  // Dynamic theme update refs
  const sceneRefs = useRef<{
    coreMat?: THREE.MeshStandardMaterial;
    metalMat?: THREE.MeshStandardMaterial;
    trimMat?: THREE.MeshStandardMaterial;
    ambient?: THREE.AmbientLight;
    keyLight?: THREE.DirectionalLight;
    rimLight?: THREE.DirectionalLight;
    particleMat?: THREE.PointsMaterial;
    requestRender?: () => void;
  }>({});

  useEffect(() => {
    themeRef.current = resolvedTheme;
    const refs = sceneRefs.current;
    const isDark = resolvedTheme === "dark";

    if (refs.coreMat) {
      refs.coreMat.color.set(isDark ? 0x0b1020 : 0x26314a);
      refs.coreMat.metalness = isDark ? 0.94 : 0.85;
      refs.coreMat.roughness = isDark ? 0.16 : 0.22;
      refs.coreMat.needsUpdate = true;
    }
    if (refs.metalMat) {
      refs.metalMat.color.set(isDark ? 0x1c253d : 0xd8dfee);
      refs.metalMat.metalness = isDark ? 0.92 : 0.78;
      refs.metalMat.roughness = isDark ? 0.22 : 0.24;
      refs.metalMat.needsUpdate = true;
    }
    if (refs.trimMat) {
      refs.trimMat.color.set(isDark ? 0x2e3b5e : 0x8b98b8);
      refs.trimMat.needsUpdate = true;
    }
    if (refs.ambient) {
      refs.ambient.intensity = isDark ? 0.7 : 1.35;
    }
    if (refs.keyLight) {
      refs.keyLight.intensity = isDark ? 2.4 : 2.1;
    }
    if (refs.rimLight) {
      refs.rimLight.intensity = isDark ? 2.8 : 1.6;
    }
    if (refs.particleMat) {
      refs.particleMat.opacity = isDark ? 0.72 : 0.45;
      refs.particleMat.color.set(isDark ? 0x67e8f9 : 0x5b21ff);
    }
    refs.requestRender?.();
  }, [resolvedTheme]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container || fallback) return;

    const width = container.clientWidth || 460;
    const height = container.clientHeight || 460;
    const isDark = themeRef.current === "dark";
    const prefersReducedMotion =
      window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;

    let renderer: THREE.WebGLRenderer;
    try {
      renderer = new THREE.WebGLRenderer({
        antialias: true,
        alpha: true,
        powerPreference: "high-performance",
      });
    } catch {
      setFallback(true);
      return;
    }

    const dprCap = width < 520 ? 1.25 : 1.75;
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, dprCap));
    renderer.setSize(width, height);
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.15;
    container.appendChild(renderer.domElement);

    const onContextLost = (e: Event) => {
      e.preventDefault();
      setFallback(true);
    };
    renderer.domElement.addEventListener("webglcontextlost", onContextLost, false);

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(36, width / height, 0.1, 100);
    camera.position.set(0, 0.15, 7.6);

    // Cinematic 3-point + emissive lighting
    const ambient = new THREE.AmbientLight(0xdbeafe, isDark ? 0.7 : 1.35);
    scene.add(ambient);

    const keyLight = new THREE.DirectionalLight(0x8b5cf6, isDark ? 2.4 : 2.1);
    keyLight.position.set(5, 4, 5);
    scene.add(keyLight);

    const rimLight = new THREE.DirectionalLight(0x22d3ee, isDark ? 2.8 : 1.6);
    rimLight.position.set(-5, -2.5, 4);
    scene.add(rimLight);

    const fillLight = new THREE.PointLight(0x2563eb, 4.5, 18);
    fillLight.position.set(0, 3.8, 3);
    scene.add(fillLight);

    // Materials
    const coreMat = new THREE.MeshStandardMaterial({
      color: isDark ? 0x0b1020 : 0x26314a,
      metalness: isDark ? 0.94 : 0.85,
      roughness: isDark ? 0.16 : 0.22,
      flatShading: true,
    });

    const metalMat = new THREE.MeshStandardMaterial({
      color: isDark ? 0x1c253d : 0xd8dfee,
      metalness: isDark ? 0.92 : 0.78,
      roughness: isDark ? 0.22 : 0.24,
    });

    const trimMat = new THREE.MeshStandardMaterial({
      color: isDark ? 0x2e3b5e : 0x8b98b8,
      metalness: 0.9,
      roughness: 0.28,
    });

    const cyanEmissiveMat = new THREE.MeshStandardMaterial({
      color: 0x06b6d4,
      emissive: 0x22d3ee,
      emissiveIntensity: 1.5,
      metalness: 0.2,
      roughness: 0.2,
    });

    const violetEmissiveMat = new THREE.MeshStandardMaterial({
      color: 0x7c3aed,
      emissive: 0x8b5cf6,
      emissiveIntensity: 1.25,
      metalness: 0.2,
      roughness: 0.25,
    });

    const wireMat = new THREE.MeshBasicMaterial({
      color: 0x60a5fa,
      wireframe: true,
      transparent: true,
      opacity: 0.22,
    });

    const geometries: THREE.BufferGeometry[] = [];
    const materials: THREE.Material[] = [
      coreMat,
      metalMat,
      trimMat,
      cyanEmissiveMat,
      violetEmissiveMat,
      wireMat,
    ];

    // Root assembly for pointer parallax
    const root = new THREE.Group();
    scene.add(root);

    // 1. Central Robotic Neural Core
    const coreGeo = new THREE.IcosahedronGeometry(1.02, 1);
    geometries.push(coreGeo);
    const coreMesh = new THREE.Mesh(coreGeo, coreMat);
    root.add(coreMesh);

    const cageGeo = new THREE.IcosahedronGeometry(1.16, 1);
    geometries.push(cageGeo);
    const cageMesh = new THREE.Mesh(cageGeo, wireMat);
    root.add(cageMesh);

    // Glowing inner optical iris
    const irisGeo = new THREE.SphereGeometry(0.46, 24, 24);
    geometries.push(irisGeo);
    const irisMesh = new THREE.Mesh(irisGeo, cyanEmissiveMat);
    irisMesh.position.z = 0.72;
    root.add(irisMesh);

    const irisBezelGeo = new THREE.TorusGeometry(0.54, 0.06, 16, 48);
    geometries.push(irisBezelGeo);
    const irisBezel = new THREE.Mesh(irisBezelGeo, metalMat);
    irisBezel.position.z = 0.8;
    root.add(irisBezel);

    // 2. Interlocking Machined Gimbal Rings
    const ring1 = new THREE.Group();
    const r1Geo = new THREE.TorusGeometry(1.62, 0.075, 20, 96);
    const r1EnergyGeo = new THREE.TorusGeometry(1.62, 0.018, 12, 96);
    geometries.push(r1Geo, r1EnergyGeo);
    ring1.add(new THREE.Mesh(r1Geo, metalMat));
    const r1Glow = new THREE.Mesh(r1EnergyGeo, cyanEmissiveMat);
    r1Glow.position.z = 0.07;
    ring1.add(r1Glow);

    // Radial robotic actuator shroud segments on Ring 1
    const finGeo = new THREE.BoxGeometry(0.24, 0.14, 0.24);
    geometries.push(finGeo);
    for (let i = 0; i < 8; i++) {
      const angle = (i / 8) * Math.PI * 2;
      const fin = new THREE.Mesh(finGeo, trimMat);
      fin.position.set(Math.cos(angle) * 1.62, Math.sin(angle) * 1.62, 0);
      fin.rotation.z = angle;
      ring1.add(fin);
    }
    ring1.rotation.x = 0.42;
    ring1.rotation.y = 0.3;
    root.add(ring1);

    const ring2 = new THREE.Group();
    const r2Geo = new THREE.TorusGeometry(2.05, 0.055, 16, 108);
    const r2EnergyGeo = new THREE.TorusGeometry(2.05, 0.015, 12, 108);
    geometries.push(r2Geo, r2EnergyGeo);
    ring2.add(new THREE.Mesh(r2Geo, trimMat));
    const r2Glow = new THREE.Mesh(r2EnergyGeo, violetEmissiveMat);
    r2Glow.position.z = -0.05;
    ring2.add(r2Glow);

    // Precision collar clamps on Ring 2
    const clampGeo = new THREE.BoxGeometry(0.42, 0.12, 0.2);
    geometries.push(clampGeo);
    for (let i = 0; i < 4; i++) {
      const angle = (i / 4) * Math.PI * 2 + Math.PI / 4;
      const clamp = new THREE.Mesh(clampGeo, metalMat);
      clamp.position.set(Math.cos(angle) * 2.05, Math.sin(angle) * 2.05, 0);
      clamp.rotation.z = angle + Math.PI / 2;
      ring2.add(clamp);
    }
    ring2.rotation.x = -0.58;
    ring2.rotation.y = -0.4;
    root.add(ring2);

    const ring3 = new THREE.Group();
    const r3Geo = new THREE.TorusGeometry(2.45, 0.022, 12, 120);
    geometries.push(r3Geo);
    ring3.add(new THREE.Mesh(r3Geo, cyanEmissiveMat));
    ring3.rotation.x = Math.PI / 2.25;
    ring3.rotation.y = 0.2;
    root.add(ring3);

    // 3. Orbiting Sensor Nodes
    const nodeGeo = new THREE.OctahedronGeometry(0.11, 0);
    geometries.push(nodeGeo);
    const nodeGroup = new THREE.Group();
    const nodes: { mesh: THREE.Mesh; radius: number; speed: number; offset: number; yAmp: number }[] = [];
    for (let i = 0; i < 6; i++) {
      const mesh = new THREE.Mesh(
        nodeGeo,
        i % 2 === 0 ? cyanEmissiveMat : violetEmissiveMat
      );
      nodeGroup.add(mesh);
      nodes.push({
        mesh,
        radius: 2.35 + (i % 2) * 0.22,
        speed: 0.35 + (i % 3) * 0.12,
        offset: (i / 6) * Math.PI * 2,
        yAmp: 0.55 + (i % 2) * 0.3,
      });
    }
    root.add(nodeGroup);

    // 4. Atmospheric Particle Field (220 subtle points)
    const particleCount = 220;
    const positions = new Float32Array(particleCount * 3);
    for (let i = 0; i < particleCount; i++) {
      const r = 3.0 + Math.random() * 2.8;
      const theta = Math.random() * Math.PI * 2;
      const phi = Math.acos(2 * Math.random() - 1);
      positions[i * 3] = r * Math.sin(phi) * Math.cos(theta);
      positions[i * 3 + 1] = r * Math.sin(phi) * Math.sin(theta);
      positions[i * 3 + 2] = r * Math.cos(phi);
    }
    const particleGeo = new THREE.BufferGeometry();
    particleGeo.setAttribute("position", new THREE.BufferAttribute(positions, 3));
    geometries.push(particleGeo);
    const particleMat = new THREE.PointsMaterial({
      color: isDark ? 0x67e8f9 : 0x5b21ff,
      size: 0.032,
      transparent: true,
      opacity: isDark ? 0.72 : 0.45,
      depthWrite: false,
    });
    materials.push(particleMat);
    const particles = new THREE.Points(particleGeo, particleMat);
    scene.add(particles);

    // Pointer parallax state
    const targetRot = { x: 0, y: 0 };
    const onPointerMove = (e: PointerEvent) => {
      const rect = container.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const nx = (e.clientX - rect.left) / rect.width - 0.5;
      const ny = (e.clientY - rect.top) / rect.height - 0.5;
      targetRot.y = nx * 0.45;
      targetRot.x = ny * 0.32;
    };
    window.addEventListener("pointermove", onPointerMove, { passive: true });

    let frameId = 0;
    let isVisible = true;
    let isTabVisible = !document.hidden;
    const clock = new THREE.Clock();

    const renderOnce = () => {
      renderer.render(scene, camera);
    };

    sceneRefs.current = {
      coreMat,
      metalMat,
      trimMat,
      ambient,
      keyLight,
      rimLight,
      particleMat,
      requestRender: renderOnce,
    };

    // Place nodes at initial frame positions
    const updateNodes = (t: number) => {
      for (const n of nodes) {
        const a = t * n.speed + n.offset;
        n.mesh.position.set(
          Math.cos(a) * n.radius,
          Math.sin(a * 1.4) * n.yAmp,
          Math.sin(a) * n.radius * 0.75
        );
        n.mesh.rotation.y = a * 2;
      }
    };

    updateNodes(0);
    renderOnce();

    const tick = () => {
      if (!isVisible || !isTabVisible || prefersReducedMotion) {
        frameId = 0;
        return;
      }
      const t = clock.getElapsedTime();

      coreMesh.rotation.y = t * 0.22;
      coreMesh.rotation.x = Math.sin(t * 0.35) * 0.14;
      cageMesh.rotation.y = -t * 0.14;
      ring1.rotation.z = t * 0.28;
      ring2.rotation.z = -t * 0.21;
      ring3.rotation.z = t * 0.16;
      particles.rotation.y = t * 0.04;
      updateNodes(t);

      // Damped pointer parallax
      root.rotation.y += (targetRot.y - root.rotation.y) * 0.05;
      root.rotation.x += (targetRot.x - root.rotation.x) * 0.05;

      renderOnce();
      frameId = window.requestAnimationFrame(tick);
    };

    const startLoop = () => {
      if (!frameId && !prefersReducedMotion && isVisible && isTabVisible) {
        frameId = window.requestAnimationFrame(tick);
      }
    };

    const observer = new IntersectionObserver(
      (entries) => {
        isVisible = entries[0]?.isIntersecting ?? true;
        if (isVisible) startLoop();
      },
      { threshold: 0.05 }
    );
    observer.observe(container);

    const onVisibilityChange = () => {
      isTabVisible = !document.hidden;
      if (isTabVisible) startLoop();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);

    const resizeObserver = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      const w = entry.contentRect.width;
      const h = entry.contentRect.height;
      if (w > 0 && h > 0) {
        camera.aspect = w / h;
        camera.updateProjectionMatrix();
        renderer.setSize(w, h);
        renderOnce();
      }
    });
    resizeObserver.observe(container);

    startLoop();

    return () => {
      if (frameId) window.cancelAnimationFrame(frameId);
      window.removeEventListener("pointermove", onPointerMove);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      observer.disconnect();
      resizeObserver.disconnect();
      renderer.domElement.removeEventListener("webglcontextlost", onContextLost);
      for (const g of geometries) g.dispose();
      for (const m of materials) m.dispose();
      renderer.dispose();
      if (renderer.domElement.parentNode === container) {
        container.removeChild(renderer.domElement);
      }
    };
  }, [fallback]);

  if (fallback) {
    return <RoboticsFallback />;
  }

  return (
    <div
      ref={containerRef}
      className="robotics-canvas-wrap"
      role="img"
      aria-label="Interactive 3D robotic intelligence core sculpture"
    />
  );
}

export default RoboticsCore3D;
