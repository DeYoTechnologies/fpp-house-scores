<?php
$cfgFile = "/home/fpp/media/config/house-scores.json";
$stFile = "/home/fpp/media/config/house-scores-status.json";
$msg = "";
if ($_SERVER['REQUEST_METHOD'] === 'POST' && isset($_POST['test'])) {
    // The running service does the test through its own queue (one queue, so a test never collides with a
    // real score moment). It picks the request up within a couple of seconds.
    $kind = ($_POST['test'] === 'takeover') ? 'takeover' : 'touchdown';
    $req = "/home/fpp/media/config/house-scores-test.request";
    $stNow = file_exists($stFile) ? json_decode(file_get_contents($stFile), true) : null;
    if (file_exists($req) || !empty($stNow['director']['test'])) {
        $msg = "A test is already running - wait for it to finish (see the log below).";
    } else {
        file_put_contents($req, json_encode(array("kind" => $kind, "t" => time())));
        $msg = ($kind == 'takeover')
            ? "Takeover test queued: after the current song, a fake Arizona State game takes over (~4 min), then the show carries on."
            : "Test queued: after the current song, a fake Utah score for 15 s, then the touchdown celebration, then the show carries on.";
    }
}
if ($_SERVER['REQUEST_METHOD'] === 'POST' && isset($_POST['cfg'])) {
    $j = json_decode($_POST['cfg'], true);
    if ($j === null) { $msg = "Not saved: that isn't valid JSON."; }
    else {
        file_put_contents($cfgFile, json_encode($j, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES));
        exec("sudo -n /bin/bash " . escapeshellarg(dirname(__FILE__) . "/scripts/postStart.sh") . " > /dev/null 2>&1");
        $msg = "Saved and restarted.";
    }
}
if ($_SERVER['REQUEST_METHOD'] === 'POST' && isset($_POST['takeover_toggle'])) {
    // Game takeover on/off per team. The running service reads it within ~5 s (no restart): off = the show keeps
    // playing and that team's scores / TD / win celebrations go between songs.
    $key = preg_replace('/[^a-z0-9_]/', '', $_POST['takeover_toggle']);
    $user = file_exists($cfgFile) ? json_decode(file_get_contents($cfgFile), true) : array();
    if (!is_array($user)) { $user = array(); }
    $def = json_decode(file_get_contents(dirname(__FILE__) . "/config.default.json"), true);
    $off = isset($user['takeover_off']) ? $user['takeover_off'] : ($def['takeover_off'] ?? array());
    if (in_array($key, $off)) { $off = array_values(array_diff($off, array($key))); $msg = "$key takeover ON."; }
    else { $off[] = $key; $msg = "$key takeover OFF - the show carries on; scores go between songs."; }
    $user['takeover_off'] = $off;
    file_put_contents($cfgFile, json_encode($user, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES));
}
$cfg = file_exists($cfgFile) ? file_get_contents($cfgFile) : file_get_contents(dirname(__FILE__) . "/config.default.json");
$st = file_exists($stFile) ? json_decode(file_get_contents($stFile), true) : null;
?>
<?php if ($_SERVER['REQUEST_METHOD'] === 'POST') { ?>
<script>if (window.history.replaceState) { window.history.replaceState(null, null, window.location.href); }</script>
<?php } ?>
<div class="container-fluid">
<h2>House Scores</h2>
<?php if ($msg) echo "<p><b>" . htmlspecialchars($msg) . "</b></p>"; ?>
<h4>Status</h4>
<?php if (!$st) { echo "<p>No status yet (the service writes one after its first check).</p>"; } else { ?>
<p>Last check: <?php echo htmlspecialchars($st['updated']); ?> &middot; <?php echo $st['live'] ? "<b>GAME LIVE</b>" : "no live game"; ?></p>
<?php if (!empty($st['director'])) { $d = $st['director']; ?>
<h3>Between-songs director</h3>
<table class="fppTable">
<tr><td>FPP</td><td><?php echo htmlspecialchars($d['fpp'] . " - playlist '" . $d['playlist'] . "' item " . $d['item'] . " " . $d['sequence']); ?></td></tr>
<tr><td>Playing (ours)</td><td><?php echo htmlspecialchars($d['playing'] ?: "-"); ?></td></tr>
<tr><td>Waiting for the song to end</td><td><?php echo htmlspecialchars($d['pending'] ?: "-"); ?></td></tr>
<tr><td>Queued</td><td><?php echo htmlspecialchars(count($d['queue']) ? implode(", ", $d['queue']) : "-"); ?></td></tr>
<tr><td>Takeover / win parties</td><td><?php echo htmlspecialchars((count($d['takeover']) ? implode(", ", $d['takeover']) : "-") . " / " . (count($d['parties']) ? implode(", ", $d['parties']) : "-")); ?></td></tr>
<tr><td>Pregame countdown</td><td><?php echo htmlspecialchars(!empty($d['pregame']) ? implode(" / ", $d['pregame']) : "-"); ?></td></tr>
<tr><td>Playoff games</td><td><?php echo htmlspecialchars(!empty($d['watch']) ? implode(" / ", $d['watch']) : "-"); ?></td></tr>
<tr><td>Test</td><td><?php echo htmlspecialchars(!empty($d['test']) ? $d['test'] : "-"); ?></td></tr>
<tr><td>Last insert</td><td><?php echo htmlspecialchars($d['last_insert'] ?: "-"); ?></td></tr>
<tr><td>Last problem</td><td><?php echo htmlspecialchars($d['last_error'] ?: "none"); ?></td></tr>
<tr><td>Checked</td><td><?php echo htmlspecialchars($d['checked']); ?></td></tr>
</table>
<?php } ?>
<ul><?php foreach ($st['games'] as $g) echo "<li>" . htmlspecialchars($g['team'] . ": " . $g['summary']) . "</li>"; ?>
<?php if (!count($st['games'])) echo "<li>No tracked games today.</li>"; ?></ul>
<?php } ?>
<form method="post" style="display:inline"><input type="hidden" name="test" value="1"><input type="submit" class="buttons" value="Test (fake Utah touchdown)"></form>
<form method="post" style="display:inline"><input type="hidden" name="test" value="takeover"><input type="submit" class="buttons" value="Takeover test (fake Arizona State game, ~4 min)"></form>
<h4>Recent log</h4>
<pre style="max-height:260px;overflow:auto;font-size:11px"><?php
foreach (array("/home/fpp/media/logs/house-scores.log") as $lf) {
    if (file_exists($lf)) {
        $lines = file($lf);
        echo htmlspecialchars("== " . basename($lf) . "\n" . implode("", array_slice($lines, -30)));
    }
}
?></pre>
<h4>Game takeovers</h4>
<p>ON = when that team plays, the house switches to its game-day look (countdown, kickoff, live score on the window)
until the final. OFF = the Christmas show keeps playing; scores and touchdowns go between songs.</p>
<?php
$cj = json_decode($cfg, true);
$defj = json_decode(file_get_contents(dirname(__FILE__) . "/config.default.json"), true);
$offNow = isset($cj['takeover_off']) ? $cj['takeover_off'] : ($defj['takeover_off'] ?? array());
foreach (($st['teams'] ?? array()) as $t) {
    if ($t['mode'] !== 'takeover') continue;
    $on = !in_array($t['key'], $offNow);
    echo '<form method="post" style="margin:4px 0"><input type="hidden" name="takeover_toggle" value="' . htmlspecialchars($t['key']) . '">'
       . '<b>' . htmlspecialchars($t['key']) . '</b>: ' . ($on ? '<span style="color:green">ON</span>' : '<span style="color:#b00">OFF</span>')
       . ' <button type="submit" class="buttons">' . ($on ? 'Turn takeover OFF' : 'Turn takeover ON') . '</button></form>';
}
?>
<h4>Teams</h4>
<ul><?php if (!empty($st['teams'])) { foreach ($st['teams'] as $t) echo "<li>" . htmlspecialchars($t['key'] . " - " . $t['league'] . " - mode: " . $t['mode']) . "</li>"; } else { $cj = json_decode($cfg, true); foreach (($cj['teams'] ?? array()) as $t) { if (is_array($t)) echo "<li>" . htmlspecialchars($t['key'] . " - " . $t['league'] . (empty($t['enabled']) ? " (off)" : "")) . "</li>"; } } ?></ul>
<p>To add a team: copy one team block in the settings below, change key, league (college-football, nfl,
mens-college-basketball, womens-college-basketball, nba, mls) and abbr (ESPN's short name, e.g. BUF); you can leave
out espn_id and it is looked up. mode: "takeover" = game-day look instead of the show, "breaks" = a 15 s score
break between every song during the game, "periods" = a score break after each quarter/half. "celebrate": e.g.
["TD"]. "party_every_min": after a win the win celebration repeats this often until the show ends. Nothing ever
plays on top of a song - it all goes between songs.
Set "enabled": false to pause a team.</p>
<h4>Settings</h4>
<form method="post">
<textarea name="cfg" rows="12" style="width:100%;font-family:monospace"><?php echo htmlspecialchars($cfg); ?></textarea>
<p><input type="submit" class="buttons" value="Save and restart"></p>
</form>
<p>Celebrations: make a playlist named <code>Sports - utah_fb_td</code> (etc.) and it will be used inside house_hours;
otherwise the window does its own flash. Log: /home/fpp/media/logs/house-scores.log</p>
</div>
