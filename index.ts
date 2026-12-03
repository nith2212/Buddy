// The app's entry. The check-in background task has to be defined before anything else loads, because Android
// can start the app's JS headless (no screens) just to draw a check-in or handle a button tap. Expo Router
// loads screens lazily, so defining it in a screen file would be too late.
import './src/lib/checkin-task';
import 'expo-router/entry';
