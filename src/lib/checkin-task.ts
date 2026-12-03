// Check-ins with buttons, even when Buddy is closed (Android; INTERVIEW_NOTES 4.29).
//
// Android leaves the buttons off a push it draws itself, so the server sends phones that can do this a data-only
// push, and this task draws the check-in with its buttons. The same task gets button taps while the app is in the
// background or closed. Loaded first, from index.ts: Android may start the app's JS with no screens just for this.

import * as Notifications from 'expo-notifications';
import * as SecureStore from 'expo-secure-store';
import * as TaskManager from 'expo-task-manager';

import { TOKEN_KEY } from '@/hooks/use-auth';
import { drawCheckin, handleCheckinResponse, parseCheckinPush } from '@/lib/checkin-flow';

export const CHECKIN_TASK = 'buddy-checkin-task';

TaskManager.defineTask<Notifications.NotificationTaskPayload>(CHECKIN_TASK, async ({ data, error }) => {
  if (error || !data) return;
  try {
    if ('actionIdentifier' in data) {
      // Taps that open the app (the notification itself, "Let's chat") are the app's to handle: it opens the chat.
      const stage = (data.notification.request.content.data as { stage?: string } | null)?.stage;
      if (data.actionIdentifier === Notifications.DEFAULT_ACTION_IDENTIFIER) return;
      if (stage === 'chat_opt_in' && data.actionIdentifier === 'yes') return;
      const token = await SecureStore.getItemAsync(TOKEN_KEY);
      if (token) await handleCheckinResponse(data, token, { openChat: () => {} });
      return;
    }
    const checkin = parseCheckinPush(data.data?.dataString);
    if (checkin) await drawCheckin(checkin);
  } catch (e) {
    console.warn('[Checkin] background task failed:', e); // never log the check-in's text or the token
  }
});

Notifications.registerTaskAsync(CHECKIN_TASK).catch((e) => console.warn('[Checkin] registerTaskAsync failed:', e));
