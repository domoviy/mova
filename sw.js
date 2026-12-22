// sw.js — Service Worker для MOVA PWA
// CACHE_VERSION оновлюється автоматично GitHub Actions при кожному деплої
const CACHE_VERSION = '1407-1b08828';
const CACHE_NAME = `mova-${CACHE_VERSION}`;
// Аудіо (mp3) живе в ОКРЕМОМУ кеші без версії. CACHE_NAME змінюється на кожен деплой, а
// activate нижче видаляє всі старі кеші — тож mp3 у ньому перекачувались би після кожного
// релізу, хоча самі файли не змінились. Актуальність mp3, як і раніше, перевіряє клієнт за
// хешем із манифесту (index.html сам видаляє застарілий запис із УСІХ кешів).
const AUDIO_CACHE = 'mova-audio';
// Збережені курси: веде сам застосунок (index.html, MovaCourse — packRead/packWrite), SW лише не стирає їх після
// деплою. Актуальність — за хешами вмісту в data/versions.json, тож качаються тільки змінені файли.
const COURSE_CACHE = 'mova-data';
// Аудіо, маніфести аудіо й .words.json лежать у Cloudflare R2 на власному домені (AUDIO_BASE
// в index.html). Для SW це чужий домен, тому нижче він явно дозволений: правила для маніфестів
// і mp3 перевіряють лише шлях (/audio/...), тож працюють для нього так само, як раніше для
// mova.now/audio/... R2 віддає CORS (Access-Control-Allow-Origin: *), тож відповіді не opaque
// і їх можна класти в кеш.
const AUDIO_ORIGIN = 'https://audio.mova.now';

const PRECACHE = [
  '/',
  '/index.html',
  '/manifest.json',
  '/icon-192.png',
  '/icon-512.png',
  // Inter — локальні woff2 файли
  '/fonts/inter-v20-latin-regular.woff2',
  '/fonts/inter-v20-latin-500.woff2',
  '/fonts/inter-v20-latin-600.woff2',
  '/fonts/inter-v20-latin-700.woff2',
  '/fonts/inter-v20-latin-800.woff2',
];

// Встановлення — кешуємо всі файли з PRECACHE
self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(cache => cache.addAll(PRECACHE))
  );
  self.skipWaiting();
});

// Активація — видаляємо старі кеші
self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(k => k !== CACHE_NAME && k !== AUDIO_CACHE && k !== COURSE_CACHE).map(k => caches.delete(k)))
    )
    // mp3, закешовані до переносу аудіо в R2 (адреси mova.now/audio/...), застосунок більше не
    // запитує — вони лише займали б місце на телефоні. Прибираємо з AUDIO_CACHE записи з
    // власного домену; записи з AUDIO_ORIGIN не чіпаємо. Після першого прибирання таких
    // записів уже немає, і наступні активації проходять цей крок миттєво.
    .then(() => caches.open(AUDIO_CACHE))
    .then(cache => cache.keys().then(reqs => Promise.all(
      reqs.filter(r => new URL(r.url).origin === self.location.origin).map(r => cache.delete(r))
    )))
    .catch(() => {})
  );
  self.clients.claim();
});

// Fetch — Cache First для шрифтів і статики, Network First для решти
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);

  // Не втручаємось у те, що не є нашою статикою: POST/PUT (баг-репорти в Cloudflare Worker,
  // Firebase Auth) і чужі домени (Firestore, googleapis, gtag тощо) — браузер обробляє їх сам,
  // без кешування. Винятки: Firebase SDK з www.gstatic.com (версійні незмінні модулі
  // firebasejs/<версія>/…) — віддаємо з кешу, щоб офлайн-старт не ламався; і аудіо з R2
  // (AUDIO_ORIGIN) — обробляється правилами для маніфестів і mp3 нижче.
  if (event.request.method !== 'GET') return;
  if (url.origin !== self.location.origin && url.hostname !== 'www.gstatic.com' && url.origin !== AUDIO_ORIGIN) return;

  // Хеші курсів — завжди з сервера, без кешу: стара копія видала б старий курс за актуальний.
  if (url.pathname === '/data/versions.json') return;

  // Cache First: шрифти, іконки — рідко змінюються
  if (url.pathname.startsWith('/fonts/') || url.pathname.match(/\.(png|ico|webp)$/)) {
    event.respondWith(
      caches.match(event.request).then(cached =>
        cached || fetch(event.request).then(res => {
          const clone = res.clone();
          caches.open(CACHE_NAME).then(c => c.put(event.request, clone));
          return res;
        })
      )
    );
    return;
  }

  // Дані курсів (data/<курс>/*.json), спільна граматика рівня (data/grammar/<файл>/*.json і
  // монолітний grammar/<файл>.js?v=…) та версійні скрипти (<курс>.js?v=…): кеш використовується
  // ЛИШЕ якщо сервер не має новішої версії. Запит іде з cache:'no-cache' — браузер обходить
  // свій HTTP-кеш і питає сервер умовним запитом (If-None-Match/ETag). Файл не змінився →
  // сервер відповідає 304 без тіла (дешево), змінився → качаємо новий і перезаписуємо кеш.
  // Мережі немає (офлайн) → віддаємо те, що в кеші. Це не залежить від того, чи змінився ?v=.
  if (url.pathname.startsWith('/data/') ||
      (url.pathname.endsWith('.js') && url.searchParams.has('v'))) {
    event.respondWith(
      fetch(event.request, { cache: 'no-cache' })
        .then(res => {
          if (res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then(c => c.put(event.request, clone));
            return res;
          }
          return caches.match(event.request).then(cached => cached || res);
        })
        .catch(() => caches.match(event.request))
    );
    return;
  }

  // index.html — мережа з тайм-аутом. Спершу чекаємо сервер до INDEX_TIMEOUT_MS: встиг — свіжа
  // версія (і копія в кеш). Не встиг (слабка мережа: метро, одна риска) і в кеші є копія — віддаємо
  // її, щоб застосунок відкрився одразу, а сервер у фоні докачує нову для наступного запуску.
  // Копії нема (перший запуск, щойно оновлений sw.js) — просто чекаємо мережу, як раніше.
  // Лише для index.html: це один файл, тож змішати старі й нові частини неможливо. Бази курсу
  // (data/ вище) свідомо без тайм-ауту — там кілька файлів, які мають бути однієї версії.
  if (url.pathname === '/' || url.pathname.endsWith('index.html')) {
    const INDEX_TIMEOUT_MS = 4000;
    const req = event.request;
    let store = Promise.resolve();
    const net = fetch(req).then(res => {
      if (res.ok) {
        const clone = res.clone();
        store = caches.open(CACHE_NAME).then(c => c.put(req, clone));
      }
      return res;
    });
    // Не даємо браузеру зупинити SW, поки фонове завантаження не допише кеш.
    event.waitUntil(net.then(() => store, () => {}).catch(() => {}));
    event.respondWith((async () => {
      const cached = await caches.match(req, { ignoreSearch: true });
      if (!cached) return net.catch(() => caches.match('/index.html'));
      const timeout = new Promise(r => setTimeout(() => r(null), INDEX_TIMEOUT_MS));
      const fresh = await Promise.race([net.catch(() => null), timeout]);
      return fresh || cached;
    })());
    return;
  }

  // Network First: манифест аудіо — джерело правди для хешів аудіо. Тепер він по шардах:
  //   /audio/<курс>/index.json                      — які шарди існують
  //   /audio/<курс>/<мова>/<швидкість>/manifest.json — хеші однієї мови й швидкості
  // (+ старий монолітний /audio/<курс>/manifest.json для перехідного періоду).
  // Застаріла відповідь тут означає неправильне рішення "кеш чи мережа"
  // для самих mp3-файлів, тому, на відміну від звичайних ресурсів,
  // ми НЕ показуємо стару версію поки паралельно йде оновлення —
  // чекаємо мережу і лише при її відсутності падаємо в кеш (офлайн).
  if (/\/audio\/[^/]+\/(?:index\.json|manifest\.json|[^/]+\/[^/]+\/manifest\.json)$/.test(url.pathname)) {
    event.respondWith(
      fetch(event.request)
        .then(res => {
          // Помилкові відповіді (напр. 404 для index.json до міграції) не кешуємо — інакше
          // вони могли б "прилипнути" й віддаватись офлайн замість справжнього файлу.
          if (res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then(c => c.put(event.request, clone));
          }
          return res;
        })
        .catch(() => caches.match(event.request))
    );
    return;
  }

  // Cache First: audio/*.mp3 — самі аудіофайли не інвалідуються тут.
  // Актуальність перевіряється на клієнті через хеш з manifest.json
  // (index.html сам вирішує, коли обійти цей кеш і перезапросити файл
  // з мережі при зміні хешу). SW лише віддає те, що просять, і кешує
  // нові завантаження — це мінімізує трафік для тисяч mp3-файлів.
  if (url.pathname.includes('/audio/') && url.pathname.endsWith('.mp3')) {
    event.respondWith(
      caches.match(event.request).then(cached =>
        cached || fetch(event.request).then(res => {
          if (res.ok) {
            const clone = res.clone();
            caches.open(AUDIO_CACHE).then(c => c.put(event.request, clone));
          }
          return res;
        })
      )
    );
    return;
  }

  // Stale While Revalidate для решти
  event.respondWith(
    caches.match(event.request).then(cached => {
      const networkFetch = fetch(event.request).then(res => {
        const clone = res.clone();
        caches.open(CACHE_NAME).then(c => c.put(event.request, clone));
        return res;
      });
      return cached || networkFetch;
    })
  );
});
