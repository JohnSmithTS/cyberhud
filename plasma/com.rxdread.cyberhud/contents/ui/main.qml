// CyberHUD wallpaper: a WebEngineView showing the dashboard served by the
// cyberhud backend on 127.0.0.1. Plasma creates one instance per screen.
import QtQuick 2.15
import QtQuick.Window 2.15
import QtWebEngine 1.10
import org.kde.plasma.core 2.0 as PlasmaCore

Item {
    id: root

    // The page is told which screen it is on (in X11 pixels), so a fullscreen window on
    // another monitor doesn't pause it.
    readonly property string baseUrl: wallpaper.configuration.Url || "http://127.0.0.1:47800/"
    readonly property real dpr: Screen.devicePixelRatio || 1
    readonly property string hudUrl: baseUrl + (baseUrl.indexOf("?") < 0 ? "?" : "&") + "screen=" +
        [Screen.virtualX, Screen.virtualY, Screen.width, Screen.height].map(v => Math.round(v * dpr)).join(",")

    // Shown until the page paints, and if the backend is down.
    Rectangle {
        anchors.fill: parent
        color: "#05010a"
    }

    WebEngineView {
        id: view
        anchors.fill: parent
        backgroundColor: "#05010a"
        url: root.hudUrl
        // Wallpaper is display-only: let clicks fall through to the desktop.
        enabled: false

        settings.javascriptCanOpenWindows: false
        settings.showScrollBars: false
        settings.focusOnNavigationEnabled: false
        settings.playbackRequiresUserGesture: true
        settings.pluginsEnabled: false

        onLoadingChanged: {
            if (loadRequest.status === WebEngineView.LoadFailedStatus) {
                retry.restart();
            }
            watchdog.answered = true;   // a load drops a probe that was still waiting
        }
        onRenderProcessTerminated: retry.restart()
    }

    // Backend not up yet (e.g. right after login) or crashed: try again.
    Timer {
        id: retry
        interval: 5000
        onTriggered: {
            view.url = Qt.binding(() => root.hudUrl);   // assigning it directly would end the binding
            view.reload();
        }
    }

    // Watchdog: the page can stop without its renderer dying (2026-10-23: a GPU error in
    // plasmashell left it frozen for over an hour). Every 30 s ask the page how long ago it
    // last polled the backend. Two bad answers in a row (stale, or none at all) reload it;
    // if the reload doesn't bring it back, restart plasmashell (restart-shell.sh). That waits
    // while the screen is locked, as nobody can see the page then, and while the backend doesn't
    // answer, as a restart can't fix that. The backend logs what it can see each time.
    // A hidden page stops polling on purpose, and one that isn't ours (error page, backend
    // down) has no beat: both count as fine, the retry timer handles the latter.
    Timer {
        id: watchdog
        interval: 30000
        repeat: true
        running: true
        property bool answered: true
        property int strikes: 0
        property bool reloaded: false
        property real restartedAt: 0
        property bool deferred: false

        function api(path) {
            return root.baseUrl.replace(/[?#].*$/, "").replace(/\/?$/, "/") + "api/" + path;
        }
        function report(name, why) {
            const xhr = new XMLHttpRequest();
            xhr.open("POST", api("event?kind=watchdog&name=" + name + "&why=" + why));
            xhr.send();
        }
        function restartShell(why) {
            const xhr = new XMLHttpRequest();
            xhr.open("GET", api("lock"));
            xhr.onreadystatechange = () => {
                if (xhr.readyState !== XMLHttpRequest.DONE) return;
                let locked = null;
                try { locked = JSON.parse(xhr.responseText).locked; } catch (e) {}
                if (locked !== false) {     // tried again at the next two bad answers
                    if (!deferred) report("deferred", why);
                    deferred = true;
                    return;
                }
                deferred = false;
                restartedAt = Date.now();
                report("restart", why);
                shell.connectSource("setsid -f sh '" +
                    Qt.resolvedUrl("../code/restart-shell.sh").toString().replace(/^file:\/\//, "") + "'");
            };
            xhr.send();
        }
        function bad(why) {
            if (++strikes < 2) return;
            strikes = 0;
            if (!reloaded) {
                reloaded = true;
                report("reload", why);
                answered = true;
                view.reload();
            } else if (Date.now() - restartedAt > 30 * 60 * 1000) {
                restartShell(why);
            }
        }

        onTriggered: {
            if (!answered) bad("hung");
            answered = false;
            view.runJavaScript("typeof hudBeat === 'number' ? [Date.now() - hudBeat, document.hidden] : null", r => {
                answered = true;
                if (r && r[0] > 20000 && !r[1]) bad("stale");
                else { strikes = 0; reloaded = false; deferred = false; }
            });
        }
    }

    PlasmaCore.DataSource {
        id: shell
        engine: "executable"
        onNewData: disconnectSource(sourceName)
    }
}
