// Gallery photos with boxes drawn by the project's detector (best_4_1.pt). g01-g15 are Wikimedia
// Commons photos (CC BY / CC BY-SA 4.0), credited on the gallery page as the licenses require;
// g16-g27 are the project's own photos (no credit fields).
const base = import.meta.env.BASE_URL;

export interface GalleryPhoto {
  src: string;
  thumb: string;
  artist?: string;
  license?: 'CC BY 4.0' | 'CC BY-SA 4.0';
  page?: string;
}

const C = 'https://commons.wikimedia.org/wiki/File:';

const raw: Omit<GalleryPhoto, 'src' | 'thumb'>[] = [
  { artist: 'Yan Werner', license: 'CC BY-SA 4.0', page: `${C}7L0A3323.jpg` },
  { artist: 'Sobiarahim', license: 'CC BY 4.0', page: `${C}A_herd_of_Arabian_Oryx_in_Dubai_Desert_Conservation_Reserve_Picture_01.jpg` },
  { artist: 'Sobiarahim', license: 'CC BY 4.0', page: `${C}A_herd_of_Arabian_Oryx_in_Dubai_Desert_Conservation_Reserve_Picture_08.jpg` },
  { artist: 'Lintophilip', license: 'CC BY-SA 4.0', page: `${C}Arabian_Oryx_in_UAE_desert.jpg` },
  { artist: 'Saudi Press Agency (SPA)', license: 'CC BY-SA 4.0', page: `${C}Uruq_Bani_Ma%27arid_Reserve,_Saudi_Arabia_(2025).jpg` },
  { artist: 'Saudi Press Agency (SPA)', license: 'CC BY-SA 4.0', page: `${C}%D8%A7%D9%84%D9%85%D9%87%D8%A7_%D8%A7%D9%84%D8%B9%D8%B1%D8%A8%D9%8A_%D9%88%D8%B3%D8%B7_%D8%A7%D9%84%D8%BA%D8%B7%D8%A7%D8%A1_%D8%A7%D9%84%D9%86%D8%A8%D8%A7%D8%AA%D9%8A_%D9%81%D9%8A_%D9%85%D8%AD%D9%85%D9%8A%D8%A9_%D8%A7%D9%84%D9%85%D9%84%D9%83_%D8%B3%D9%84%D9%85%D8%A7%D9%86_%D8%A7%D9%84%D9%85%D9%84%D9%83%D9%8A%D8%A9_%D8%A8%D9%85%D9%86%D8%B7%D9%82%D8%A9_%D8%AA%D8%A8%D9%88%D9%83_(2023).jpg` },
  { artist: 'Explorerinmountain', license: 'CC BY-SA 4.0', page: `${C}Sunset_in_the_sands.jpg` },
  { artist: 'Sobiarahim', license: 'CC BY 4.0', page: `${C}Arabian_Gazelle_in_Dubai_Desert_Conservation_Reserve_Picture_02.jpg` },
  { artist: 'Sobiarahim', license: 'CC BY 4.0', page: `${C}Arabian_Gazelle_in_Dubai_Desert_Conservation_Reserve_Picture_07.jpg` },
  { artist: 'Sobiarahim', license: 'CC BY 4.0', page: `${C}Arabian_Gazelles_in_Dubai_Desert_Conservation_Reserve_Picture_05.jpg` },
  { artist: 'Josephyousry', license: 'CC BY-SA 4.0', page: `${C}Arabian_Gazels.jpg` },
  { artist: 'Missnarjesss', license: 'CC BY-SA 4.0', page: `${C}Arabian_sand_gazelles_Dubai.jpg` },
  { artist: 'AhmedAlAwadhi7', license: 'CC BY-SA 4.0', page: `${C}Sand_Gazelle_1.jpg` },
  { artist: 'AhmedAlAwadhi7', license: 'CC BY-SA 4.0', page: `${C}Sand_Gazelle_3.jpg` },
  { artist: 'Julien Renoult', license: 'CC BY 4.0', page: `${C}Acacia_Gazelle_(Gazella_arabica_ssp._acaciae),_HaDarom,_IL.jpg` },
  { },
  { },
  { },
  { },
  { },
  { },
  { },
  { },
  { },
  { },
  { },
  { },
];

export const galleryPhotos: GalleryPhoto[] = raw.map((p, i) => {
  const name = `g${String(i + 1).padStart(2, '0')}.jpg`;
  return { ...p, src: `${base}assets/images/gallery/${name}`, thumb: `${base}assets/images/gallery/thumbs/${name}` };
});

export const LICENSE_URL: Record<NonNullable<GalleryPhoto['license']>, string> = {
  'CC BY 4.0': 'https://creativecommons.org/licenses/by/4.0/',
  'CC BY-SA 4.0': 'https://creativecommons.org/licenses/by-sa/4.0/',
};

/** A fresh random pick on every page load. */
export function randomPhotos(n: number): GalleryPhoto[] {
  const a = [...galleryPhotos];
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a.slice(0, n);
}
