# std
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

# extern
import pygame
import pygame_gui

# local
import axon
import axonkit
from shooter.backend.arduino import MotorState
from shooter.screens import ScreenId
from shooter.types import (
    KeyMapAction,
    LaserFire,
    LaserLockPhase,
    WormBehavior,
    XDirection,
    YDirection,
    laser_lock,
)

# relative
from .._util import create_manager
from ._behavior_panel import BehaviorPanel
from ._feed_panel import FeedPanel
from ._fire_panel import FirePanel
from ._layout import HomeLayout
from ._marker_panel import MarkerPanel
from ._stage_panel import StagePanel
from ._state import HomeState
from ._status_bar_panel import StatusBarPanel
from ._status_panel import StatusPanel

# type-check only imports
if TYPE_CHECKING:
    from shooter.app import AppConfig, AppContext


__all__ = ["HomeScreen"]


_CANCELS_CENTERING: frozenset[KeyMapAction] = frozenset(
    {
        KeyMapAction.MOVE_LEFT,
        KeyMapAction.MOVE_RIGHT,
        KeyMapAction.MOVE_UP,
        KeyMapAction.MOVE_DOWN,
        KeyMapAction.JOG_LEFT,
        KeyMapAction.JOG_RIGHT,
        KeyMapAction.JOG_UP,
        KeyMapAction.JOG_DOWN,
        KeyMapAction.FIRE,
        KeyMapAction.DESTROY,
        KeyMapAction.GRID,
    }
)
"""
Actions that take over from an in-progress centering sequence. Moving by hand
makes the plan wrong, and firing part-way through a sequence would hit the wrong
spot. Escape cancels too, and is handled separately as it is not in the keymap.
"""


@dataclass(frozen=True, kw_only=True)
class _FireRequest:
    """
    A fire the user asked for that has not been sent to the arduino yet.
    """

    duration: int
    """
    Time in milliseconds to fire for.
    """

    destroy: bool
    """
    Whether this is a destroy-fire, which needs no worm response.
    """


class HomeScreen(axon.Screen[ScreenId]):
    # instance vars
    _ctx: AppContext
    _state: HomeState

    _jogging: bool
    """
    Whether the last movement sent from the keyboard was a jog that has not been
    stopped, so that releasing its key does not stop a move that replaced it.
    """

    _fire_request: _FireRequest | None
    """
    The fire waiting for the laser to be free, if any. No movement is sent while
    one is waiting, as it could keep the laser busy and delay the fire further.
    """

    def __init__(self, ctx: AppContext) -> None:
        # instance vars
        self._ctx = ctx
        self._jogging = False
        self._fire_request = None
        self._state = HomeState.new(
            ctx.cfg,
            ctx.state,
        )

        # create
        manager = create_manager(self._ctx)
        root = _HomeScreenRoot(manager, self._ctx, self._state)

        # init parent
        super().__init__(manager, root)

    @override
    def on_process_event(self, event: pygame.Event) -> ScreenId | None:
        if event.type == pygame.KEYDOWN and not self._is_typing():
            action = self._ctx.cfg.KEYMAP.get(event.key)

            # the user takes the stage back off an in-progress centering
            # sequence. dropping the plan is enough to stop it: at most one of
            # its commands is outstanding, and that one runs to its end
            if event.key == pygame.K_ESCAPE or action in _CANCELS_CENTERING:
                self._state.centering.value = None

            match action:
                case KeyMapAction.MOVE_LEFT:
                    self._move(XDirection.LEFT, YDirection.NONE)
                case KeyMapAction.MOVE_RIGHT:
                    self._move(XDirection.RIGHT, YDirection.NONE)
                case KeyMapAction.MOVE_UP:
                    self._move(XDirection.NONE, YDirection.UP)
                case KeyMapAction.MOVE_DOWN:
                    self._move(XDirection.NONE, YDirection.DOWN)
                case KeyMapAction.JOG_LEFT:
                    self._jog(XDirection.LEFT, YDirection.NONE)
                case KeyMapAction.JOG_RIGHT:
                    self._jog(XDirection.RIGHT, YDirection.NONE)
                case KeyMapAction.JOG_UP:
                    self._jog(XDirection.NONE, YDirection.UP)
                case KeyMapAction.JOG_DOWN:
                    self._jog(XDirection.NONE, YDirection.DOWN)
                case KeyMapAction.FIRE:
                    if self._laser_unlocked():
                        self._request_fire(
                            _FireRequest(
                                duration=self._state.fire_duration.value,
                                destroy=False,
                            )
                        )
                case KeyMapAction.DESTROY:
                    if not self._state.data_needed.value:
                        self._request_fire(
                            _FireRequest(
                                duration=self._ctx.cfg.DESTROY_FIRE_DURATION,
                                destroy=True,
                            )
                        )
                case KeyMapAction.GRID:
                    ...
                case KeyMapAction.SKIP_DATA:
                    if self._state.last_fire.value and self._state.data_needed.value:
                        self._ctx.data.add_skipped_fire(
                            self._state.last_fire.value,
                            room_temp=self._state.room_temp.value,
                            room_humidity=self._state.room_humidity.value,
                        )
                        self._state.data_needed.value = False
                        self._state.lock_fire.value = None
                case KeyMapAction.CONTRAST_DEC:
                    self._state.contrast.value = max(
                        self._state.contrast.value - self._ctx.cfg.CONTRAST_STEP,
                        self._ctx.cfg.MIN_CONTRAST,
                    )
                case KeyMapAction.CONTRAST_INC:
                    self._state.contrast.value = min(
                        self._state.contrast.value + self._ctx.cfg.CONTRAST_STEP,
                        self._ctx.cfg.MAX_CONTRAST,
                    )
                case KeyMapAction.BEHAVIOR_OMEGA:
                    self._ctx.data.add_behavior(
                        WormBehavior.OMEGA,
                        room_temp=self._state.room_temp.value,
                        room_humidity=self._state.room_humidity.value,
                    )
                case KeyMapAction.BEHAVIOR_PIROUETTE:
                    self._ctx.data.add_behavior(
                        WormBehavior.PIROUETTE,
                        room_temp=self._state.room_temp.value,
                        room_humidity=self._state.room_humidity.value,
                    )
                case KeyMapAction.BEHAVIOR_PAUSE:
                    self._ctx.data.add_behavior(
                        WormBehavior.PAUSE,
                        room_temp=self._state.room_temp.value,
                        room_humidity=self._state.room_humidity.value,
                    )
                case KeyMapAction.BEHAVIOR_FORWARD:
                    self._ctx.data.add_behavior(
                        WormBehavior.FORWARD,
                        room_temp=self._state.room_temp.value,
                        room_humidity=self._state.room_humidity.value,
                    )
                case KeyMapAction.BEHAVIOR_REVERSAL:
                    self._ctx.data.add_behavior(
                        WormBehavior.REVERSAL,
                        room_temp=self._state.room_temp.value,
                        room_humidity=self._state.room_humidity.value,
                    )

        if event.type == pygame.KEYUP and not self._is_typing():
            action = self._ctx.cfg.KEYMAP.get(event.key)
            match action:
                case (
                    KeyMapAction.JOG_LEFT
                    | KeyMapAction.JOG_RIGHT
                    | KeyMapAction.JOG_UP
                    | KeyMapAction.JOG_DOWN
                ):
                    self._stop_jog()

        return None

    @override
    def on_update(self, dt: float) -> None:
        self._drive_fire()
        self._drive_centering()

    def _request_fire(self, request: _FireRequest) -> None:
        """
        Fire as soon as the laser is free, which may be right away. Ignored if
        another fire is already waiting.
        """
        if self._fire_request is not None:
            return

        self._fire_request = request
        self._drive_fire()

        # some backends count the motor as keeping the laser busy, so a jog that
        # is still held would make the fire wait forever
        if self._fire_request is not None:
            self._stop_jog()

    def _drive_fire(self) -> None:
        """
        Send the waiting fire, if there is one and the laser is free. It is only
        recorded here, so its time is when it was sent, not when it was asked
        for.
        """
        request = self._fire_request
        if request is None or self._ctx.arduino.laser_busy():
            return

        self._fire_request = None
        fire = LaserFire(duration=request.duration)
        self._ctx.arduino.fire(fire.duration)
        if request.destroy:
            self._ctx.data.add_destroy_fire(
                fire,
                room_temp=self._state.room_temp.value,
                room_humidity=self._state.room_humidity.value,
            )
        else:
            self._state.num_fires.value += 1
            self._state.last_fire.value = fire
            self._state.lock_fire.value = fire
            self._state.data_needed.value = True

    def _move(self, xdir: XDirection, ydir: YDirection) -> None:
        """
        Send a bounded move, unless a fire is waiting or the motor is busy with
        anything but a jog.
        """
        if self._fire_request is not None:
            # TODO: warn the user that the move was not sent
            return

        arduino = self._ctx.arduino
        jogging = arduino.motor_state().value is MotorState.JOGGING
        if arduino.motor_busy() and not jogging:
            # TODO: warn the user that the move was not sent
            return

        self._jogging = False
        arduino.move(
            xdir,
            ydir,
            self._state.steps_per_move.value,
            self._state.move_speed.value,
        )

    def _jog(self, xdir: XDirection, ydir: YDirection) -> None:
        """
        Start a jog, unless a fire is waiting or a bounded move is executing.
        """
        if self._fire_request is not None:
            # TODO: warn the user that the jog was not sent
            return

        arduino = self._ctx.arduino
        if arduino.motor_state().value is MotorState.MOVING:
            # TODO: warn the user that the jog was not sent
            return

        self._jogging = True
        arduino.jog(xdir, ydir, self._state.move_speed.value)

    def _stop_jog(self) -> None:
        """
        Stop the jog started by `_jog`, if it is still the current movement.
        """
        if self._jogging:
            self._jogging = False
            self._ctx.arduino.stop_motor()

    def _drive_centering(self) -> None:
        """
        Send the next command of an in-progress centering sequence.

        One command is issued per idle stage, so the plan is only ever one
        command deep and can be abandoned between any two of them.
        """

        # nothing to center
        plan = self._state.centering.value
        if plan is None:
            return

        # a waiting fire goes first
        if self._fire_request is not None:
            return

        # wait for the stage and the laser, so the stage never moves during a
        # fire. a command that is pending, queued, or in flight all read as
        # busy, so this cannot run ahead of it
        if self._ctx.arduino.busy():
            return

        # take the next move, keeping the rest for later frames
        (xdir, ydir), rest = plan.pop()
        self._ctx.arduino.move(xdir, ydir, plan.steps, self._state.move_speed.value)
        self._state.centering.value = rest

    def _laser_unlocked(self) -> bool:
        lock = laser_lock(
            self._state.lock_fire.value,
            flash_duration=self._ctx.cfg.FLASH_DURATION,
            lock_duration=self._ctx.cfg.COUNTDOWN_LENGTH,
            data_needed=self._state.data_needed.value,
        )
        return lock.phase is LaserLockPhase.UNLOCKED

    def _is_typing(self) -> bool:
        focused = self._manager.get_focus_set()  # type: ignore[no-untyped-call]
        if not focused:
            return False
        return any(
            isinstance(
                el,
                (
                    pygame_gui.elements.UITextEntryLine,
                    pygame_gui.elements.UITextEntryBox,
                ),
            )
            for el in focused
        )


class _HomeScreenRoot(axon.Component):
    def __init__(
        self,
        manager: pygame_gui.UIManager,
        ctx: AppContext,
        state: HomeState,
    ) -> None:
        # layout metrics
        lt = HomeLayout(window_w=ctx.cfg.WINDOW_W, window_h=ctx.cfg.WINDOW_H)

        # background
        bg = axonkit.Background(
            manager=manager,
            size=ctx.cfg.WINDOW_SIZE,
        )

        # widths
        right_panels_w = lt.video_w
        left_panels_w = lt.window_w - (lt.video_w + lt.border)

        # heights
        top_panels_h = lt.window_h - (lt.status_bar_h + lt.border)

        # status bar
        status_bar_panel_rect = pygame.Rect(0, 0, lt.window_w, lt.status_bar_h)
        status_bar_panel_rect.bottomleft = (0, 0)
        StatusBarPanel(
            manager=manager,
            container=bg.element,
            rect=status_bar_panel_rect,
            state=state,
            anchors={"bottom": "bottom"},
        )

        # left column
        _LeftPanels(
            manager=manager,
            container=bg.element,
            rect=(0, 0, left_panels_w, top_panels_h),
            ctx=ctx,
            lt=lt,
            state=state,
        )

        # right column
        right_panels_rect = pygame.Rect(0, 0, right_panels_w, top_panels_h)
        right_panels_rect.topright = (0, 0)
        _RightPanels(
            manager=manager,
            container=bg.element,
            rect=right_panels_rect,
            lt=lt,
            ctx=ctx,
            state=state,
            anchors={"right": "right"},
        )


class _LeftPanels(axon.Widget):
    def __init__(
        self,
        manager: pygame_gui.UIManager,
        container: pygame_gui.core.IContainerLikeInterface | None,
        rect: axon.RectLike,
        ctx: AppContext,
        lt: HomeLayout,
        state: HomeState,
        anchors: dict[str, str | pygame_gui.core.interfaces.IUIElementInterface]
        | None = None,
    ) -> None:
        # parent init
        super().__init__(manager, container, rect, anchors)

        # convert rect
        rect = axon.as_rect(rect)

        # heights
        marker_panel_h = MarkerPanel.content_h(lt)
        behavior_panel_h = BehaviorPanel.content_h(lt)
        fire_panel_h = rect.h - (marker_panel_h + behavior_panel_h + (2 * lt.border))

        marker_panel = MarkerPanel(
            manager=manager,
            container=self.element,
            rect=(0, 0, rect.w, marker_panel_h),
            lt=lt,
            state=state,
        )

        behavior_panel = BehaviorPanel(
            manager=manager,
            container=self.element,
            rect=(0, lt.border, rect.w, behavior_panel_h),
            ctx=ctx,
            lt=lt,
            state=state,
            anchors={"top": "top", "top_target": marker_panel.element},
        )

        FirePanel(
            manager=manager,
            container=self.element,
            rect=(0, lt.border, rect.w, fire_panel_h),
            ctx=ctx,
            lt=lt,
            state=state,
            anchors={"top": "top", "top_target": behavior_panel.element},
        )


class _RightPanels(axon.Widget):
    def __init__(
        self,
        manager: pygame_gui.UIManager,
        container: pygame_gui.core.IContainerLikeInterface | None,
        rect: axon.RectLike,
        lt: HomeLayout,
        ctx: AppContext,
        state: HomeState,
        anchors: dict[str, str | pygame_gui.core.interfaces.IUIElementInterface]
        | None = None,
    ) -> None:
        # parent init
        super().__init__(manager, container, rect, anchors)

        # convert rect
        rect = axon.as_rect(rect)

        # heights
        top_panels_h = rect.h - (FeedPanel.content_h(lt) + lt.border)

        # top panels
        top_panels = _TopPanels(
            manager=manager,
            container=self.element,
            rect=(0, 0, rect.w, top_panels_h),
            lt=lt,
            cfg=ctx.cfg,
            state=state,
        )

        # feed panel
        FeedPanel(
            manager=manager,
            container=self.element,
            rect=(0, lt.border, rect.w, FeedPanel.content_h(lt)),
            lt=lt,
            ctx=ctx,
            state=state,
            anchors={"top": "top", "top_target": top_panels.element},
        )


class _TopPanels(axon.Widget):
    def __init__(
        self,
        manager: pygame_gui.UIManager,
        container: pygame_gui.core.IContainerLikeInterface | None,
        rect: axon.RectLike,
        lt: HomeLayout,
        cfg: AppConfig,
        state: HomeState,
        anchors: dict[str, str | pygame_gui.core.interfaces.IUIElementInterface]
        | None = None,
    ) -> None:
        # parent init
        super().__init__(manager, container, rect, anchors)

        # convert rect
        rect = axon.as_rect(rect)

        # widths
        status_panel_w = rect.w - (lt.stage_panel_w + lt.border)

        # stage panel
        stage_panel = StagePanel(
            manager=manager,
            container=self.element,
            rect=(0, 0, lt.stage_panel_w, rect.h),
            lt=lt,
            cfg=cfg,
            state=state,
        )

        # status panel
        StatusPanel(
            manager=manager,
            container=self.element,
            rect=(lt.border, 0, status_panel_w, rect.h),
            lt=lt,
            cfg=cfg,
            state=state,
            anchors={"left": "left", "left_target": stage_panel.element},
        )
