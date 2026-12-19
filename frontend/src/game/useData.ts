import { useCallback, useEffect, useRef, useState } from 'react';
import { AppState } from 'react-native';
import { useFocusEffect } from 'expo-router';
import { useAuth } from '../context/AuthContext';

/**
 * Loads data for the signed-in user and exposes loading / pull-to-refresh state.
 * `load` receives the user id; it is re-run whenever `deps` change.
 */
export function useUserData<T>(load: (userId: string) => Promise<T>, deps: unknown[] = []) {
  const { user } = useAuth();
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const loadRef = useRef(load);
  loadRef.current = load;

  const run = useCallback(async () => {
    if (!user?.id) return;
    try {
      setData(await loadRef.current(user.id));
      setError(null);
    } catch (e) {
      console.warn('Load failed', e);
      setError(e);
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user?.id, ...deps]);

  useEffect(() => {
    run();
  }, [run]);

  const refresh = useCallback(() => {
    setRefreshing(true);
    run();
  }, [run]);

  return { data, setData, loading, refreshing, refresh, reload: run, error, userId: user?.id ?? '' };
}

/**
 * Runs `check` each time the screen comes back into view: when it gains focus, and when the app
 * returns to the foreground with it on screen (the app lock covers a screen without blurring it).
 * For things that change while the app isn't looking, such as a decision by our team.
 * `check` must be memoised. It gets `onScreen`, which turns false once the screen is left, so an
 * answer that arrives late can be dropped instead of overwriting something newer.
 */
export function useOnReturn(check: (onScreen: () => boolean) => void) {
  useFocusEffect(
    useCallback(() => {
      let here = true;
      const run = () => check(() => here);
      run();
      const sub = AppState.addEventListener('change', (state) => {
        if (state === 'active') run();
      });
      return () => {
        here = false;
        sub.remove();
      };
    }, [check]),
  );
}
