import {WebView} from '@amazon-devices/webview';
import WebViewTurboModule from '@amazon-devices/webview/dist/spec/TurboModuleInterface';
import * as React from 'react';
import {useCallback, useEffect, useRef, useState} from 'react';
import {View, StyleSheet} from 'react-native';
import {
  useHideSplashScreenCallback,
  usePreventHideSplashScreen,
} from '@amazon-devices/react-native-kepler';
import {
  WebViewErrorEvent,
  WebViewNavigationEvent,
} from '@amazon-devices/webview/dist/types/WebViewTypes';

/* Where the media server lives. The Pi has a fixed address on the home LAN.
 * Change this line and rebuild if the Pi ever moves.
 *
 * Note that the Vega virtual device cannot reach the LAN at all: it sits
 * behind QEMU user-mode networking and sees the build machine as 10.0.2.2,
 * so testing in the emulator means pointing this at a server on the Mac. */
const SERVER = 'http://192.168.1.12:8000';

/* The WebView switches Android's cleartext-traffic check on for itself, and
 * with it on it refuses to navigate to any http:// URL, failing the load
 * with net::ERR_CLEARTEXT_NOT_PERMITTED. The media server is plain HTTP on a
 * home LAN and has no certificate to offer, so the check has to go.
 *
 * Calling this once at import time is not enough. The WebView lives in a
 * system bundle on the device which is evaluated after this module, and it
 * sets the flag back to true underneath us, so the call is repeated on every
 * navigation and again after a failure. */
const allowCleartext = () => {
  try {
    WebViewTurboModule.setCheckCleartextPermitted(false);
  } catch (e) {
    /* An older WebView without the setter: nothing to undo. */
  }
};

allowCleartext();

const MAX_ATTEMPTS = 4;

export const App = () => {
  const webRef = useRef(null);
  const [attempt, setAttempt] = useState(0);

  /* The splash screen stays up until the library page has actually painted,
   * so a slow first load from the Pi never shows an empty black screen. */
  usePreventHideSplashScreen();
  const hideSplashScreenCallback = useHideSplashScreenCallback();

  useEffect(() => {
    allowCleartext();
  }, []);

  /* The WebView has no reload() method, so changing its key is how a second
   * navigation is triggered. */
  const retry = useCallback(() => {
    allowCleartext();
    setAttempt(previous =>
      previous + 1 >= MAX_ATTEMPTS ? previous : previous + 1,
    );
  }, []);

  return (
    <View style={styles.container}>
      <WebView
        key={'attempt-' + attempt}
        ref={webRef}
        style={styles.webview}
        /* Without this the remote's D-pad never reaches the page and the
         * whole point of the shell is lost. */
        allowSystemKeyEvents
        allowsDefaultMediaControl
        domStorageEnabled
        hasTVPreferredFocus
        javaScriptEnabled
        mediaPlaybackRequiresUserAction={false}
        mixedContentMode="compatibility"
        /* ?tv=1 tells the page it is being shown on a television:
         * the remote drives playback directly, there is no window to
         * make fullscreen, and there is no pointer. A browser loads the
         * same page without it and behaves as it always has. */
        source={{uri: SERVER + '/?tv=1'}}
        onLoadStart={(_event: WebViewNavigationEvent) => {
          allowCleartext();
        }}
        onLoad={(_event: WebViewNavigationEvent) => {
          hideSplashScreenCallback();
        }}
        onError={({nativeEvent: {description}}: WebViewErrorEvent) => {
          if (String(description).indexOf('CLEARTEXT') !== -1) {
            retry();
            return;
          }
          /* Any other failure - the Pi asleep, the server not yet up - would
           * otherwise leave the splash screen on forever. */
          hideSplashScreenCallback();
        }}
      />
    </View>
  );
};

const styles = StyleSheet.create({
  container: {flex: 1},
  webview: {backgroundColor: '#000000'},
});
