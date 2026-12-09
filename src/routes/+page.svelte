<script lang="ts">
	import { onMount } from 'svelte';
	import { fade } from 'svelte/transition';
	import { gameData, settings, gameState, tracklist, selectedTracklist } from '$lib/stores';
	import { TracklistGenerator, deezerPlayer, SettingsService } from '$lib/services';
	import type { GameMode, Player } from '$lib/types';
	import LoadingScreen from '$lib/components/ui/screens/LoadingScreen.svelte';
	import HomeScreen from '$lib/components/ui/screens/HomeScreen.svelte';
	import ClassicGameScreen from '$lib/components/game/ClassicGameScreen.svelte';
	import BuzzerGameScreen from '$lib/components/game/BuzzerGameScreen.svelte';
	import BingoGameScreen from '$lib/components/game/BingoGameScreen.svelte';
	import TimelineGameScreen from '$lib/components/game/TimelineGameScreen.svelte';
	import GameScreen from '$lib/components/game/GameScreen.svelte';
	import { decompress, LAUNCH_PARAM_KEYS, parseLaunchParams } from '$lib/utils';
	import { DEFAULT_TRACKLISTS } from '$lib/data/defaultTracklists';
	import { toast } from '$lib/stores';

	let { data } = $props();

	// Store reference to the generator for the current game
	let generator: TracklistGenerator | null = $state(null);
	let currentMode: GameMode | null = $state(null);
	let currentPlayers: Player[] = $state([]);
	let isSoloMode = $state(false);

	/**
	 * Imports a shared custom tracklist from the 'addTracklist' URL parameter.
	 * @returns The id of the imported (or already present) tracklist, or null.
	 */
	async function importTracklistFromURL(param: string): Promise<string | null> {
		try {
			const decompressed = await decompress(decodeURIComponent(param));
			const tracklist = JSON.parse(decompressed);

			// Validate tracklist structure (custom tracklists require name and config)
			if (!tracklist.name || !tracklist.config) {
				throw new Error('Invalid tracklist format');
			}

			// Ensure migrated fields are present
			if (!tracklist.kind) tracklist.kind = 'custom';
			if (!tracklist.id) tracklist.id = crypto.randomUUID();

			// Check if tracklist with this id already exists
			const existingTracklists = SettingsService.loadCustomTracklists();
			const exists = existingTracklists.some((t) => t.id === tracklist.id);

			if (exists) {
				toast.error('A tracklist with this name already exists');
			} else {
				SettingsService.saveCustomTracklist(tracklist);
				toast.success(`Tracklist "${tracklist.name}" added successfully!`);
			}
			return tracklist.id;
		} catch (error) {
			console.error('Error processing shared tracklist:', error);
			toast.error('Failed to import shared tracklist');
			return null;
		}
	}

	function resolveTracklistId(id: string): string | null {
		const lower = id.toLowerCase();
		const preset = DEFAULT_TRACKLISTS.find((t) => t.id === lower);
		if (preset) return preset.id;
		return SettingsService.loadCustomTracklists().some((t) => t.id === id) ? id : null;
	}

	/**
	 * Applies setup parameters from the URL (see LAUNCH_PARAM_KEYS), e.g.
	 * `/?mode=timeline&tracklist=baroque&target=10`, then strips them from the address bar.
	 * Runs synchronously after settings.load() so HomeScreen mounts with the overrides.
	 */
	async function handleLaunchParams() {
		const url = new URL(window.location.href);
		const params = url.searchParams;
		const addTracklistParam = params.get('addTracklist');
		const hasLaunchParams = LAUNCH_PARAM_KEYS.some((key) => params.has(key));
		if (!addTracklistParam && !hasLaunchParams) return;

		const overrides = parseLaunchParams(params, resolveTracklistId);
		if (Object.keys(overrides).length > 0) {
			settings.update((s) => ({ ...s, ...overrides }));
			if (overrides.trackLength) deezerPlayer.setTrackLength(overrides.trackLength);
		}

		for (const key of [...LAUNCH_PARAM_KEYS, 'addTracklist']) params.delete(key);
		window.history.replaceState({}, document.title, url.pathname + url.search + url.hash);

		if (addTracklistParam) {
			const importedId = await importTracklistFromURL(addTracklistParam);
			// A shared custom tracklist is selected unless the link names another one
			if (importedId && !overrides.selectedTracklist) {
				settings.update((s) => ({ ...s, selectedTracklist: importedId }));
			}
		}
	}

	onMount(() => {
		// Load settings from localStorage, then layer any URL-supplied setup on top
		settings.load();
		handleLaunchParams();
	});

	function handleStartGame(mode: GameMode, players: Player[], solo: boolean) {
		if (!$gameData) return;

		currentMode = mode;
		currentPlayers = players;
		isSoloMode = solo;

		// Create a generator with filtered data using selected tracklist
		generator = new TracklistGenerator($gameData, $selectedTracklist, {
			requireWorkYear: mode === 'classic' || mode === 'timeline'
		});

		// Initialize empty tracklist - we'll sample tracks on demand
		tracklist.set([]);

		// Initialize player with settings
		deezerPlayer.setTrackLength($settings.trackLength);

		gameState.set('game');
	}

	function handleBackToHome() {
		generator = null;
		currentMode = null;
		currentPlayers = [];
		isSoloMode = false;
		gameState.set('home');
	}

	function handleLoadingReady() {
		if ($gameState === 'loading') {
			gameState.set('home');
		}
	}
</script>

{#if $gameState === 'loading'}
	<div in:fade={{ duration: 300, delay: 300 }} out:fade={{ duration: 300 }}>
		<LoadingScreen onReady={handleLoadingReady} />
	</div>
{:else if $gameState === 'home'}
	<div in:fade={{ duration: 300, delay: 300 }} out:fade={{ duration: 300 }}>
		<HomeScreen onStart={handleStartGame} pageviews24h={data.pageviews24h ?? null} />
	</div>
{:else if $gameState === 'game' && generator && currentMode}
	<div in:fade={{ duration: 300, delay: 300 }} out:fade={{ duration: 300 }}>
		<GameScreen
			generator={generator!}
			numberOfTracks={$settings.numberOfTracks}
			mode={currentMode}
			players={currentPlayers}
			{isSoloMode}
			enableScoring={currentMode === 'bingo' ? false : $settings.enableScoring}
			ignoreTrackLength={currentMode === 'buzzer'}
			onHome={handleBackToHome}
		>
			{#if currentMode === 'classic'}
				<ClassicGameScreen />
			{:else if currentMode === 'buzzer'}
				<BuzzerGameScreen />
			{:else if currentMode === 'timeline'}
				<TimelineGameScreen
					players={currentPlayers}
					target={$settings.timelineTarget}
					{isSoloMode}
				/>
			{:else}
				<BingoGameScreen />
			{/if}
		</GameScreen>
	</div>
{/if}
