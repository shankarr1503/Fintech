import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Animated, Easing, Share, StyleSheet, Text, View } from 'react-native';
import { useRouter } from 'expo-router';
import { Feather } from '@expo/vector-icons';
import { SafeAreaView } from 'react-native-safe-area-context';
import { getReceipt, Receipt } from '../../src/services/receipt';
import { getPaymentStatus, isNoPaymentForKey, paymentByKey } from '../../src/services/api';
import { useOnReturn } from '../../src/game/useData';
import { VoxelCoin } from '../../src/ui/three/Voxel';
import { Amount, Button, Divider, Label, NATIVE, Small, useStatusBar } from '../../src/ui/kit';
import { C, F, GUTTER, R, STATUS_BG, themed } from '../../src/ui/theme';

// Each state gets its own colour, icon and plain-language explanation.
const STATE = {
  // Muted green, slate, ochre and brick; each state also has its own icon and title,
  // so nothing depends on colour alone.
  success: { bg: STATUS_BG.success, icon: 'check', title: 'Paid' },
  pending: { bg: STATUS_BG.pending, icon: 'clock', title: 'Waiting for the bank' },
  on_hold: { bg: STATUS_BG.on_hold, icon: 'pause', title: 'On hold' },
  failed: { bg: STATUS_BG.failed, icon: 'x', title: 'Payment failed' },
  unknown: { bg: STATUS_BG.unknown, icon: 'help-circle', title: 'Checking your payment' },
} as const;

const EXPLAIN: Record<string, string> = {
  pending: "Your bank hasn't confirmed yet. Most payments complete within a minute. We'll notify you either way; please don't pay again.",
  unknown: "We didn't get a clear answer about this payment, so we're checking whether it went through. Please don't pay again until we know.",
  on_hold: 'Held for a routine security check. No money has moved. We will update you within 24 hours.',
  failed: "If your bank shows a debit, it reverses it automatically by the next working day. See the Refund Policy if it doesn’t.",
};
const STILL_PENDING = "Your bank still hasn't confirmed. In rare cases this takes a few hours. We'll notify you when it settles, and Activity shows the latest status. Please don't pay again.";
const STILL_UNKNOWN = "We still can't confirm this payment. Check Activity before you pay again, so you don't pay twice.";
// The server says, in its own words, that it has no payment for this key (`isNoPaymentForKey`; a 404 from
// a proxy is not that). It answers so only when none is pending, on hold or paid: it never lets go of a
// key that has such a payment, and the payment answers for its key even once the key's own record is
// gone (idempotency_abort in backend/app/services/payments.py and payment_by_key in
// backend/app/routers/upi.py, pinned by the backend's tests). So this is true whether the request
// never arrived or was taken and then refused, e.g. because another payment of theirs was in progress.
// The app can't tell those two apart, so the wording doesn't either.
const NOT_SENT = 'This payment was not sent, so no money left your account. You can try again';

// The server reconciles payments stuck in pending after 2 minutes (RECONCILE_AFTER), so poll past that,
// backing off from 2s to 15s between checks.
const POLL_FOR_MS = 5 * 60_000;
const POLL_FIRST_MS = 2000;
const POLL_MAX_MS = 15_000;

export default function PaymentSuccess() {
  const router = useRouter();
  const [r, setR] = useState<Receipt | null>(getReceipt());
  const pop = useRef(new Animated.Value(0)).current;
  const rise = useRef(new Animated.Value(0)).current;
  useStatusBar('light');

  useEffect(() => {
    if (!r) {
      router.replace('/(tabs)');
      return;
    }
    Animated.sequence([
      Animated.spring(pop, { toValue: 1, friction: 5, tension: 90, useNativeDriver: NATIVE }),
      Animated.timing(rise, { toValue: 1, duration: 380, easing: Easing.out(Easing.cubic), useNativeDriver: NATIVE }),
    ]).start();
  }, [r, router, pop, rise]);

  // On hold: our team decides it later, usually long after this screen was opened. If the receipt
  // is still (or again) on screen then, e.g. the app was reopened to it, it must not go on saying
  // "no money has moved" about a payment that has since been sent. Ask each time it comes back into view.
  const heldTxn = r?.status === 'on_hold' ? r.txnId : '';
  useOnReturn(
    useCallback(
      (onScreen) => {
        if (!heldTxn) return;
        getPaymentStatus(heldTxn)
          .then((latest) => {
            if (!onScreen() || latest.status === 'on_hold') return;
            setR((cur) =>
              cur && cur.status === 'on_hold'
                ? { ...cur, status: latest.status, reason: latest.reason, coins: latest.coins_earned ?? cur.coins, ref: latest.rail_ref || cur.ref }
                : cur,
            );
          })
          .catch(() => {}); // offline: the receipt stays as it was, and is asked again next time
      },
      [heldTxn],
    ),
  );

  // Pending or unknown: keep asking for the final answer, one request at a time. Late answers after
  // unmount or after a final state are ignored.
  const first = useRef(r).current;
  // A held payment that has been released is waiting for the bank like any other.
  const released = first?.status === 'on_hold' && r?.status === 'pending';
  const watch = useMemo<Receipt | null>(() => (first && released ? { ...first, status: 'pending' } : first), [first, released]);
  const [stillPending, setStillPending] = useState(false);
  useEffect(() => {
    if (!watch || (watch.status !== 'pending' && watch.status !== 'unknown') || (!watch.txnId && !watch.key)) return;
    const key = watch.key;
    let txnId = watch.txnId;
    // Has the app seen this payment's key on the server? A receipt that starts as pending was told so by
    // the server (it answered "processing" for the key); one that starts as unknown learns it from an
    // answer below. False only means the app hasn't seen it, not that the server never had it.
    let received = watch.status === 'pending';
    let notFound = false;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let delay = POLL_FIRST_MS;
    const started = Date.now();
    const tick = async () => {
      try {
        // No transaction id yet (the server had not stored the payment, or we don't know if it got the
        // request): find it by the idempotency key.
        const latest = txnId ? await getPaymentStatus(txnId) : await paymentByKey(key!);
        if (cancelled) return;
        received = true;
        notFound = false;
        // The server has it, so it's no longer unknown, only waiting.
        if (latest.status === 'processing' || latest.status === 'pending') setR((cur) => cur && (cur.status === 'unknown' ? { ...cur, status: 'pending' } : cur));
        if (!txnId && latest.transaction_id) {
          txnId = latest.transaction_id as string;
          setR((cur) => cur && { ...cur, txnId: latest.transaction_id, ref: latest.rail_ref || latest.transaction_id });
        }
        if (latest.status !== 'pending' && latest.status !== 'processing') {
          cancelled = true;
          setR(
            (cur) =>
              cur && { ...cur, status: latest.status, reason: latest.reason, coins: latest.coins_earned ?? cur.coins, reward: latest.reward ?? cur.reward, ref: latest.rail_ref || cur.ref },
          );
          return;
        }
      } catch (e: any) {
        // offline, server busy, an answer that can't be read, or the payment hasn't reached the server
        // (yet): try again on the next tick
        if (cancelled) return;
        // Only the API's own "no payment for this key" counts. Any other 404 (something in front of the
        // API answered) tells us nothing, like any other unreadable answer: keep asking.
        notFound = !txnId && isNoPaymentForKey(e);
        if (notFound && received) {
          // The key was there and is gone: the request was refused or failed after the server took it,
          // e.g. it gave up waiting behind another payment, and no payment is pending or paid for it
          // (see NOT_SENT). Waiting on would end in "still pending, don't pay again" for a payment
          // that doesn't exist, so say now that it wasn't sent.
          cancelled = true;
          setR((cur) => cur && (cur.status === 'pending' ? { ...cur, status: 'failed', reason: NOT_SENT } : cur));
          return;
        }
      }
      if (Date.now() - started >= POLL_FOR_MS) {
        // Minutes later the server's latest answer is still that it has no payment for the key. The app
        // never saw the key there, which doesn't tell it whether the request never arrived or the server
        // took it and let go of it before our first answer. Either way no payment is pending or paid for
        // it (see NOT_SENT), and a request this old can't still be on its way. If the latest answer was
        // anything else (unreachable, unreadable, a 404 that isn't the API's), nothing is claimed.
        if (notFound) setR((cur) => cur && (cur.status === 'unknown' ? { ...cur, status: 'failed', reason: NOT_SENT } : cur));
        else setStillPending(true);
        return;
      }
      delay = Math.min(delay * 1.5, POLL_MAX_MS);
      timer = setTimeout(tick, delay);
    };
    timer = setTimeout(tick, delay);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [watch]);

  if (!r) return null;
  const state = STATE[r.status] ?? STATE.success;
  const ok = r.status === 'success';
  const when = new Date(r.at);
  const reward = r.reward;
  const quests = reward?.quests_completed ?? [];
  const badges = reward?.new_achievements ?? [];
  const totalCoins = r.coins + (reward?.coins_earned ?? 0);

  const share = () =>
    Share.share({
      message: `${state.title}: ₹${r.amount.toLocaleString('en-IN')} to ${r.name} (${r.upi}) on ${when.toLocaleString('en-IN')}. Ref ${r.ref}.`,
    }).catch(() => {});

  const rest = { opacity: rise, transform: [{ translateY: rise.interpolate({ inputRange: [0, 1], outputRange: [16, 0] }) }] };

  return (
    <View style={[styles.root, { backgroundColor: state.bg }]} testID={`receipt-${r.status}`}>
      <SafeAreaView style={{ flex: 1 }}>
        <View style={styles.top}>
          <Animated.View style={[styles.check, { transform: [{ scale: pop }] }]}>
            <Feather name={state.icon} size={40} color={state.bg} />
          </Animated.View>
          <Text style={styles.paid} accessibilityRole="header">
            {state.title}
          </Text>
          <Amount value={r.amount} display size={60} color="#FFFFFF" testID="paid-amount" />
          <Text style={styles.to}>to {r.name}</Text>
          <Text style={styles.meta}>
            {when.toLocaleDateString('en-IN', { day: 'numeric', month: 'short' })}, {when.toLocaleTimeString('en-IN', { hour: 'numeric', minute: '2-digit' })}
          </Text>
          {!ok && (
            <Text style={styles.explain} accessibilityLiveRegion="polite">
              {r.reason && r.status === 'failed' ? `${r.reason}. ` : ''}
              {stillPending && r.status === 'pending' ? STILL_PENDING : stillPending && r.status === 'unknown' ? STILL_UNKNOWN : EXPLAIN[r.status]}
            </Text>
          )}
        </View>

        <Animated.View style={[styles.sheet, rest]}>
          {ok && (totalCoins > 0 || quests.length || badges.length) ? (
            <>
              <View style={styles.rewardRow}>
                <VoxelCoin size={44} spin={0} flipIn accessibilityLabel="Coins earned" />
                <View style={{ marginLeft: 12, flex: 1 }}>
                  <Text style={styles.rewardTitle}>
                    +{totalCoins} coins{reward?.xp_earned ? `  ·  +${reward.xp_earned} XP` : ''}
                  </Text>
                  {[...quests.map((q) => `Quest done: ${q.title}`), ...badges.map((b) => `New badge: ${b.name}`)].map((t) => (
                    <Small key={t} style={{ marginTop: 2 }}>
                      {t}
                    </Small>
                  ))}
                  {reward?.leveled_up ? <Small color={C.goldDeep}>You reached level {reward.level}</Small> : null}
                </View>
              </View>
              <Divider />
            </>
          ) : null}
          <View style={styles.detail}>
            <Label>To</Label>
            <Text style={styles.detailVal} numberOfLines={1}>{r.upi}</Text>
          </View>
          {r.from ? (
            <View style={styles.detail}>
              <Label>From</Label>
              <Text style={styles.detailVal}>{r.from}</Text>
            </View>
          ) : null}
          {r.note ? (
            <View style={styles.detail}>
              <Label>Note</Label>
              <Text style={styles.detailVal}>{r.note}</Text>
            </View>
          ) : null}
          <View style={styles.detail}>
            <Label>{r.status === 'success' ? 'UPI ref' : 'Reference'}</Label>
            <Text style={styles.detailVal} selectable>
              {r.ref}
            </Text>
          </View>

          <View style={{ flexDirection: 'row', gap: 10, marginTop: 18 }}>
            {r.status === 'failed' ? (
              <Button
                label="Try again"
                kind="secondary"
                icon="rotate-ccw"
                style={{ flex: 1 }}
                onPress={() => router.replace({ pathname: '/pay/amount', params: { to: r.upi, name: r.name } })}
              />
            ) : (
              <Button label="Share" kind="secondary" icon="share" style={{ flex: 1 }} onPress={share} />
            )}
            <Button label="Done" style={{ flex: 1 }} onPress={() => router.replace('/(tabs)')} testID="done-btn" />
          </View>
        </Animated.View>
      </SafeAreaView>
    </View>
  );
}

const styles = themed(() => StyleSheet.create({
  root: { flex: 1 },
  top: { flex: 1, alignItems: 'center', justifyContent: 'center', paddingHorizontal: GUTTER },
  check: { width: 84, height: 84, borderRadius: 20, backgroundColor: '#F2F0EA', alignItems: 'center', justifyContent: 'center', marginBottom: 20 },
  paid: { fontFamily: F.medium, fontSize: 15, color: '#E3E8DE', letterSpacing: 1.2, textTransform: 'uppercase' },
  to: { fontFamily: F.semibold, fontSize: 18, color: '#F2F0EA', marginTop: 4 },
  explain: { fontFamily: F.regular, fontSize: 14, lineHeight: 21, color: '#F2F0EA', opacity: 0.9, textAlign: 'center', marginTop: 14, maxWidth: 320 },
  meta: { fontFamily: F.regular, fontSize: 14, color: '#E3E8DE', marginTop: 6 },
  sheet: { backgroundColor: C.paper, marginHorizontal: 12, marginBottom: 12, borderRadius: R.lg, padding: 20 },
  rewardRow: { flexDirection: 'row', alignItems: 'center', paddingBottom: 14 },
  rewardTitle: { fontFamily: F.semibold, fontSize: 16, color: C.ink, fontVariant: ['tabular-nums'] },
  detail: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', paddingTop: 12, gap: 16 },
  detailVal: { fontFamily: F.medium, fontSize: 14, color: C.ink, flexShrink: 1, textAlign: 'right' },
}));
