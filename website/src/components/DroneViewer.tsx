import { useEffect, useRef } from 'react';

// model-viewer (~250 KB) and the drone model (~1.1 MB) load only when the section comes near.
const MODEL_VIEWER = 'https://ajax.googleapis.com/ajax/libs/model-viewer/3.4.0/model-viewer.min.js';
function loadModelViewer() {
  if (customElements.get('model-viewer') || document.querySelector(`script[src="${MODEL_VIEWER}"]`)) return;
  const s = document.createElement('script');
  s.type = 'module';
  s.src = MODEL_VIEWER;
  document.head.appendChild(s);
}
import { motion, useInView } from 'framer-motion';
import { useLang } from '../context/LangContext';

export default function DroneViewer() {
  const { t } = useLang();
  const ref = useRef(null);
  const inView = useInView(ref, { once: true, margin: '-100px' });
  const near = useInView(ref, { once: true, margin: '800px' });
  useEffect(() => {
    if (near) loadModelViewer();
  }, [near]);

  // A finger moving on the model turns the drone, never the page. touch-action alone is not
  // honoured everywhere (iOS Safari inside model-viewer), so the move is also cancelled here.
  const stageRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const block = (e: TouchEvent) => {
      if (e.cancelable) e.preventDefault();
    };
    stage.addEventListener('touchmove', block, { passive: false });
    return () => stage.removeEventListener('touchmove', block);
  }, []);

  return (
    <section id="hardware" className="container fade-in py-16" ref={ref}>
      <motion.div
        initial={{ opacity: 0, y: 30 }}
        animate={inView ? { opacity: 1, y: 0 } : {}}
        transition={{ duration: 0.7 }}
        className="section-header"
      >
        <h2>{t.drone_3d_title}</h2>
        <div className="section-divider" />
      </motion.div>

      <motion.div
        initial={{ opacity: 0, scale: 0.96 }}
        animate={inView ? { opacity: 1, scale: 1 } : {}}
        transition={{ duration: 0.8, delay: 0.2 }}
        className="hardware-split"
      >
        <div className="glass hardware-card p-8">
          <div
            className="drone-stage"
            ref={stageRef}
            dangerouslySetInnerHTML={{
              __html: `
                <model-viewer
                  src="${import.meta.env.BASE_URL}DRONE.glb"
                  alt="A 3D model of the Hima drone"
                  auto-rotate
                  camera-controls
                  touch-action="none"
                  class="drone-model"
                  style="width: 100%; height: 480px; display: block; margin: 0 auto; background-color: rgba(0, 0, 0, 0.2); border-radius: 8px; outline: none;"
                  ar
                  ar-modes="webxr scene-viewer quick-look"
                  tone-mapping="neutral"
                  shadow-intensity="1"
                  environment-image="legacy"
                  exposure="1"
                  autoplay
                  interaction-prompt="none"
                >
                  <div class="progress-bar hide" slot="progress-bar">
                    <div class="update-bar"></div>
                  </div>
                </model-viewer>
              `,
            }}
          />
          <p className="hardware-description mt-4 text-center">
            {t.drone_3d_desc}
          </p>
        </div>
      </motion.div>
    </section>
  );
}
