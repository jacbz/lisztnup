import {
	ALL_EDGES,
	NUMBER_OF_TRACKS_OPTIONS,
	PLAYER_COLORS,
	TIMELINE_TARGET_OPTIONS,
	type GameMode,
	type GameSettings,
	type PlayerEdge
} from '$lib/types';

/** Query parameters that preconfigure the home screen, e.g. `/?mode=timeline&tracklist=baroque&target=10`. */
export const LAUNCH_PARAM_KEYS = [
	'mode',
	'tracklist',
	'target',
	'tracks',
	'length',
	'scoring',
	'players'
] as const;

const GAME_MODES: readonly GameMode[] = ['timeline', 'classic', 'buzzer', 'bingo'];
const MAX_PLAYERS = 10;
const MAX_PLAYER_NAME_LENGTH = 20;

function parseInteger(raw: string | null): number | null {
	if (raw === null || !/^\d+$/.test(raw.trim())) return null;
	return Number(raw.trim());
}

function parseBoolean(raw: string | null): boolean | null {
	const value = raw?.trim().toLowerCase();
	if (value === '1' || value === 'true' || value === 'on' || value === 'yes') return true;
	if (value === '0' || value === 'false' || value === 'off' || value === 'no') return false;
	return null;
}

/** Same seating PlayerSetup produces when adding players one by one. */
function edgeForPlayer(index: number, count: number): PlayerEdge {
	if (count === 2) return index === 0 ? 'bottom' : 'top';
	return ALL_EDGES[index % ALL_EDGES.length];
}

function parsePlayers(raw: string | null): GameSettings['players'] | null {
	if (raw === null) return null;
	const seen = new Set<string>();
	const names: string[] = [];
	for (const part of raw.split(',')) {
		const name = part.trim().slice(0, MAX_PLAYER_NAME_LENGTH).trim();
		const key = name.toLowerCase();
		if (!name || seen.has(key)) continue;
		seen.add(key);
		names.push(name);
		if (names.length >= MAX_PLAYERS) break;
	}
	if (names.length === 0) return null;
	return names.map((name, i) => ({
		name,
		color: PLAYER_COLORS[i % PLAYER_COLORS.length],
		edge: edgeForPlayer(i, names.length)
	}));
}

/**
 * Translates launch query parameters into settings overrides. Invalid or unknown
 * values are dropped silently so a half-broken shared link still applies the rest.
 *
 * @param resolveTracklistId Maps a user-supplied tracklist id to a known id, or null.
 */
export function parseLaunchParams(
	params: URLSearchParams,
	resolveTracklistId: (id: string) => string | null
): Partial<GameSettings> {
	const overrides: Partial<GameSettings> = {};

	const mode = params.get('mode')?.trim().toLowerCase();
	if (mode && (GAME_MODES as readonly string[]).includes(mode)) {
		overrides.gameMode = mode as GameMode;
	}

	const tracklist = params.get('tracklist')?.trim();
	const tracklistId = tracklist ? resolveTracklistId(tracklist) : null;
	if (tracklistId) overrides.selectedTracklist = tracklistId;

	const target = parseInteger(params.get('target'));
	if (target !== null && (TIMELINE_TARGET_OPTIONS as readonly number[]).includes(target)) {
		overrides.timelineTarget = target;
	}

	const tracks = parseInteger(params.get('tracks'));
	if (tracks !== null && (NUMBER_OF_TRACKS_OPTIONS as readonly number[]).includes(tracks)) {
		overrides.numberOfTracks = tracks;
	}

	const length = parseInteger(params.get('length'));
	if (length !== null && length >= 5 && length <= 30) overrides.trackLength = length;

	const scoring = parseBoolean(params.get('scoring'));
	if (scoring !== null) overrides.enableScoring = scoring;

	const players = parsePlayers(params.get('players'));
	if (players) overrides.players = players;

	return overrides;
}
