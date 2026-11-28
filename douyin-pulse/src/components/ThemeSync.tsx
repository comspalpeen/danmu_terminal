'use client';

import { useEffect } from 'react';

export function syncThemeFromStorage() {
  try {
    const isPink = localStorage.getItem('app-theme') === 'pink';
    document.documentElement.classList.toggle('theme-pink', isPink);
  } catch {
    // ignore storage errors
  }
}

export default function ThemeSync() {
  useEffect(() => {
    syncThemeFromStorage();

    const handleStorage = (e: StorageEvent) => {
      if (!e.key || e.key === 'app-theme') {
        syncThemeFromStorage();
      }
    };

    const handleThemeEvent = () => syncThemeFromStorage();

    window.addEventListener('storage', handleStorage);
    window.addEventListener('focus', handleThemeEvent);
    window.addEventListener('app-theme-change', handleThemeEvent);

    return () => {
      window.removeEventListener('storage', handleStorage);
      window.removeEventListener('focus', handleThemeEvent);
      window.removeEventListener('app-theme-change', handleThemeEvent);
    };
  }, []);

  return null;
}
