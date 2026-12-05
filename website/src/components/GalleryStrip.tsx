import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { motion } from 'framer-motion';
import { Images, ArrowRight, ChevronLeft, ChevronRight, X } from 'lucide-react';
import { useLang } from '../context/LangContext';
import { randomPhotos } from '../data/gallery';

interface GalleryStripProps {
  onNavigateGallery: () => void;
}

/** A short random preview of the gallery under the hero video; a new pick on every load.
 *  A card opens the photo here; the viewer offers Back and the full gallery. */
export default function GalleryStrip({ onNavigateGallery }: GalleryStripProps) {
  const { lang, t } = useLang();
  const [photos] = useState(() => randomPhotos(6));
  const [open, setOpen] = useState<number | null>(null);

  const close = useCallback(() => setOpen(null), []);
  const step = useCallback(
    (d: number) => setOpen((i) => (i === null ? null : (i + d + photos.length) % photos.length)),
    [photos.length],
  );

  useEffect(() => {
    if (open === null) return;
    document.body.style.overflow = 'hidden';
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close();
      if (e.key === 'ArrowLeft') step(-1);
      if (e.key === 'ArrowRight') step(1);
    };
    window.addEventListener('keydown', onKey);
    return () => {
      document.body.style.overflow = '';
      window.removeEventListener('keydown', onKey);
    };
  }, [open, close, step]);

  return (
    <>
      <div className="gallery-strip__cards">
        {photos.map((p, i) => (
          <motion.button
            key={p.src}
            type="button"
            className="gallery-strip__card glass"
            whileHover={{ y: -8, transition: { duration: 0.2 } }}
            onClick={() => setOpen(i)}
            aria-label={`${t.nav_gallery} ${i + 1}`}
          >
            <img loading="lazy" src={p.thumb} alt="" />
          </motion.button>
        ))}
      </div>

      {open !== null &&
        createPortal(
          <div
            className="lightbox"
            role="dialog"
            aria-modal="true"
            aria-label={t.nav_gallery}
            onClick={(e) => {
              if (e.target === e.currentTarget) close();
            }}
          >
            <button className="lightbox-btn lightbox-close" type="button" aria-label="Close" onClick={close}>
              <X size={20} />
            </button>
            <button className="lightbox-btn lightbox-prev" type="button" aria-label="Previous" onClick={() => step(-1)}>
              <ChevronLeft size={22} />
            </button>
            <figure className="lightbox-figure">
              <img src={photos[open].src} alt={`${t.nav_gallery} ${open + 1}`} />
              <div className="lightbox-actions">
                <button type="button" className="video-gallery-btn" onClick={close}>
                  <ArrowRight size={16} className="lightbox-back-icon" />
                  <span>{lang === 'ar' ? 'رجوع' : 'Back'}</span>
                </button>
                <button
                  type="button"
                  className="video-gallery-btn"
                  onClick={() => {
                    close();
                    onNavigateGallery();
                  }}
                >
                  <Images size={16} />
                  <span>{t.nav_gallery}</span>
                </button>
              </div>
            </figure>
            <button className="lightbox-btn lightbox-next" type="button" aria-label="Next" onClick={() => step(1)}>
              <ChevronRight size={22} />
            </button>
          </div>,
          document.body,
        )}
    </>
  );
}
