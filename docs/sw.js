/* 경기도 입찰 허브 — PWA 서비스 워커
 * 원칙
 *  1) 외부(타 도메인) 요청은 절대 가로채지 않는다. (Supabase 인증/DB, CDN 그대로 통과)
 *  2) 공고 데이터·HTML 은 네트워크 우선 → 실패했을 때만 캐시(오프라인) 폴백.
 *  3) 정적 자산(CSS·이미지·매니페스트)은 캐시를 즉시 주고 뒤에서 갱신(Stale-While-Revalidate).
 */
const VERSION = 'bid-hub-v5';
const CORE_CACHE = `${VERSION}-core`;
const DATA_CACHE = `${VERSION}-data`;
const ASSET_CACHE = `${VERSION}-asset`;

/* 첫 설치 때 미리 받아 둘 앱 껍데기 */
const PRECACHE_URLS = [
  './',
  './index.html',
  './v2.html',
  './sim.html',
  './guide.html',
  './feedback.html',
  './auth.html',
  './admin.html',
  './privacy.html',
  './terms.html',
  './common.css',
  './tailwind-bundle.css',
  './auth-client.js',
  './pwa-register.js',
  './manifest.webmanifest',
  './assets/brand-icon.svg',
  './assets/favicon-32.png',
  './assets/apple-touch-icon.png',
  './assets/icon-192.png',
  './assets/icon-512.png',
];

/* 항상 최신을 우선하는 데이터 파일 (확장자만 보고 판단하지 않고 파일명으로 지정) */
const DATA_FILES = new Set([
  'summary.json',
  'open_data.json',
  'data.json',
  'data.js',
  'awards.json',
  'awards.js',
  'agency_stats.json',
  'agency_stats.js',
  'notified_ids.json',
  'supabase-config.js',
  'auth-client.js',
]);

const isHttp = (url) => url.protocol === 'http:' || url.protocol === 'https:';

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CORE_CACHE);
    // 한 파일이 빠져도 설치는 계속되도록 개별 처리
    await Promise.all(PRECACHE_URLS.map(async (path) => {
      try {
        const res = await fetch(new Request(path, { cache: 'reload' }));
        if (res && res.ok) await cache.put(path, res);
      } catch (err) {
        /* 오프라인이거나 아직 없는 파일은 다음 방문 때 채워진다 */
      }
    }));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.map((key) => {
      // 이전 버전(bid-hub-*) 캐시만 정리하고, 다른 앱이 쓴 캐시는 건드리지 않는다
      const isOurs = key.startsWith('bid-hub-');
      const isCurrent = [CORE_CACHE, DATA_CACHE, ASSET_CACHE].includes(key);
      return isOurs && !isCurrent ? caches.delete(key) : null;
    }));
    await self.clients.claim();
  })());
});

self.addEventListener('message', (event) => {
  const data = event.data || {};
  if (data.type === 'SKIP_WAITING') self.skipWaiting();
  if (data.type === 'GET_VERSION' && event.source) {
    event.source.postMessage({ type: 'VERSION', version: VERSION });
  }
});

function fileOf(url) {
  const name = url.pathname.split('/').pop() || '';
  return name.toLowerCase();
}

/* 검색어(?t=...)가 달라도 같은 캐시 항목을 쓰도록 정규화한 키 */
function cacheKeyFor(request, url) {
  return `${url.origin}${url.pathname}`;
}

async function networkFirst(request, cacheName) {
  const url = new URL(request.url);
  const key = cacheKeyFor(request, url);
  const cache = await caches.open(cacheName);
  try {
    const res = await fetch(request);
    if (res && (res.ok || res.type === 'opaque')) {
      cache.put(key, res.clone()).catch(() => {});
    }
    return res;
  } catch (err) {
    const cached = await cache.match(key) || await cache.match(request, { ignoreSearch: true });
    if (cached) return cached;
    throw err;
  }
}

async function staleWhileRevalidate(request, cacheName) {
  const url = new URL(request.url);
  const key = cacheKeyFor(request, url);
  const cache = await caches.open(cacheName);
  const cached = await cache.match(key);
  const network = fetch(request).then((res) => {
    if (res && res.ok) cache.put(key, res.clone()).catch(() => {});
    return res;
  }).catch(() => null);
  if (cached) {
    // 백그라운드 갱신은 기다리지 않는다
    network.catch(() => {});
    return cached;
  }
  const fresh = await network;
  if (fresh) return fresh;
  throw new Error('offline-and-uncached');
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  let url;
  try { url = new URL(request.url); } catch (err) { return; }

  // 1) 외부 도메인(Supabase·CDN·폰트 등)은 손대지 않고 그대로 통과
  if (!isHttp(url) || url.origin !== self.location.origin) return;

  // 2) 인증·DB 관련 경로도 항상 직접 통신
  const path = url.pathname.toLowerCase();
  if (path.includes('/auth/v1/') || path.includes('/rest/v1/') || path.includes('/realtime/')) return;

  const file = fileOf(url);
  const isNavigation = request.mode === 'navigate';
  const isHtml = isNavigation || file.endsWith('.html') || file === '' || path.endsWith('/');

  if (isHtml) {
    event.respondWith(networkFirst(request, CORE_CACHE).catch(async () => {
      const cache = await caches.open(CORE_CACHE);
      return (await cache.match('./index.html')) || (await cache.match('./')) ||
        new Response('<h1>오프라인</h1><p>네트워크에 연결한 뒤 다시 열어 주세요.</p>',
          { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
    }));
    return;
  }

  if (DATA_FILES.has(file)) {
    event.respondWith(networkFirst(request, DATA_CACHE));
    return;
  }

  if (file.endsWith('.css') || file.endsWith('.js') || file.endsWith('.png') ||
      file.endsWith('.jpg') || file.endsWith('.jpeg') || file.endsWith('.svg') ||
      file.endsWith('.webmanifest') || file.endsWith('.ico') || file.endsWith('.woff2')) {
    event.respondWith(staleWhileRevalidate(request, ASSET_CACHE));
    return;
  }

  // 그 밖의 동일 출처 요청은 네트워크 우선
  event.respondWith(networkFirst(request, ASSET_CACHE));
});
