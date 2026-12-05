import { useState, useCallback, useEffect } from 'react';
import { ArrowLeft, ChevronLeft, ChevronRight, X } from 'lucide-react';
import { useLang } from '../context/LangContext';
import { galleryPhotos, LICENSE_URL } from '../data/gallery';

const galleryItems = galleryPhotos;

interface GalleryPageProps {
  onNavigateHome: () => void;
}

export default function GalleryPage({ onNavigateHome }: GalleryPageProps) {
  const { t, lang } = useLang();
  const [lightboxIndex, setLightboxIndex] = useState<number | null>(null);

  const openLightbox = (i: number) => {
    setLightboxIndex(i);
    document.body.style.overflow = 'hidden';
  };

  const closeLightbox = () => {
    setLightboxIndex(null);
    document.body.style.overflow = '';
  };

  const prev = useCallback(() => {
    setLightboxIndex((i) =>
      i !== null ? (i - 1 + galleryItems.length) % galleryItems.length : null
    );
  }, []);

  const next = useCallback(() => {
    setLightboxIndex((i) =>
      i !== null ? (i + 1) % galleryItems.length : null
    );
  }, []);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (lightboxIndex === null) return;
      if (e.key === 'Escape') closeLightbox();
      if (e.key === 'ArrowLeft') prev();
      if (e.key === 'ArrowRight') next();
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [lightboxIndex, prev, next]);

  return (
    <main className="container gallery-page">
      <div className="section-header">
        <h2>{t.gallery_title}</h2>
        <p>{t.gallery_sub}</p>
      </div>

      {galleryItems.length === 0 ? (
        <p className="gallery-empty">{t.gallery_empty}</p>
      ) : (
        <div className="gallery-grid" id="gallery-grid">
          {galleryItems.map((item, i) => {
            return (
              <button
                key={item.src}
                type="button"
                className="gallery-item glass"
                onClick={() => openLightbox(i)}
              >
                <img loading="lazy" src={item.thumb} alt={`Gallery ${i + 1}`} />
              </button>
            );
          })}
        </div>
      )}

      <p className="gallery-credits">
        {lang === 'ar'
          ? 'المربعات رسمها نموذج حِمى. صور ويكيميديا كومنز من تصوير: '
          : 'Boxes drawn by the Hima detector. Wikimedia Commons photos by: '}
        {galleryItems.filter((p) => p.artist && p.license).map((p, i) => (
          <span key={p.src}>
            {i > 0 && ' · '}
            <a href={p.page} target="_blank" rel="noopener noreferrer">{p.artist}</a>{' '}
            (<a href={LICENSE_URL[p.license!]} target="_blank" rel="noopener noreferrer">{p.license}</a>)
          </span>
        ))}
      </p>

      <div className="gallery-back">
        <button
          type="button"
          onClick={onNavigateHome}
          className="btn btn-primary"
        >
          <ArrowLeft size={16} />
          <span>{t.gallery_back}</span>
        </button>
      </div>

      {lightboxIndex !== null && (
        <div
          className="lightbox"
          role="dialog"
          aria-modal="true"
          aria-label="Image viewer"
          onClick={(e) => {
            if (e.target === e.currentTarget) closeLightbox();
          }}
        >
          <button
            className="lightbox-btn lightbox-close"
            type="button"
            aria-label="Close"
            onClick={closeLightbox}
          >
            <X size={20} />
          </button>
          <button
            className="lightbox-btn lightbox-prev"
            type="button"
            aria-label="Previous"
            onClick={prev}
          >
            <ChevronLeft size={22} />
          </button>
          <figure className="lightbox-figure">
            <img
              src={galleryItems[lightboxIndex].src}
              alt={`Gallery ${lightboxIndex + 1}`}
            />
          </figure>
          <button
            className="lightbox-btn lightbox-next"
            type="button"
            aria-label="Next"
            onClick={next}
          >
            <ChevronRight size={22} />
          </button>
        </div>
      )}
    </main>
  );
}
