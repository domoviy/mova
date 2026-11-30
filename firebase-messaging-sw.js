// MOVA — веб-пуші «друг підбадьорив» (Firebase Cloud Messaging).
// Окремий service worker зі своєю областю (/firebase-cloud-messaging-push-scope) — основний sw.js
// (кеш застосунку) не чіпає. Реєструє його index.html (pushEnable), лише коли людина ввімкнула сповіщення.
// Пуш приходить із готовим заголовком і текстом (server/firebase/functions) — SDK показує його сам;
// дотик відкриває https://mova.now/ (fcmOptions.link), а застосунок при відкритті показує вікно підбадьорення.
importScripts('https://www.gstatic.com/firebasejs/10.12.0/firebase-app-compat.js');
importScripts('https://www.gstatic.com/firebasejs/10.12.0/firebase-messaging-compat.js');

firebase.initializeApp({
  apiKey: 'AIzaSyAxY0dxMiCDtpQBsDgrrOm2Q7tTZWfe98c',
  authDomain: 'mova-b.firebaseapp.com',
  projectId: 'mova-b',
  storageBucket: 'mova-b.firebasestorage.app',
  messagingSenderId: '961357218910',
  appId: '1:961357218910:web:7c4ff747076a6349de20cf',
});
firebase.messaging();
