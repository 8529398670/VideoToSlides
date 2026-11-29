"""Themes: someone's own list, the admin's defaults everyone else follows, and
only shapes theme.js can paint."""
from __future__ import annotations

from app.tests.route_support import RoutesTestCase


def theme_list(*names: str) -> list[dict]:
    return [{"id": name, "name": name, "mode": "light", "accent": "#1F5FD6", "second": "#0b7a75"} for name in names]


class ThemeRoutesTest(RoutesTestCase):
    def mine(self, cookie: str) -> tuple[object, bool, str]:
        status, me = self.call("GET", "/api/me", cookie=cookie)
        self.assertEqual(status, 200)
        return me["themes"], me["themes_custom"], me["theme_id"]

    def post(self, cookie: str, path: str, body: dict, csrf: bool = True) -> tuple[int, object]:
        if csrf:
            body = dict(body, csrf_token=self.csrf(cookie))
        return self.call("POST", path, cookie=cookie, body=body)

    def test_they_follow_the_defaults_until_changed(self) -> None:
        # Nothing saved anywhere: the browser's built-in themes.
        self.assertEqual(self.mine(self.user_cookie), (None, False, ""))

        # An admin's defaults reach everyone without their own list.
        status, reply = self.post(self.owner_cookie, "/api/admin/theme-defaults", {"themes": theme_list("one", "two")})
        self.assertEqual(status, 200, reply)
        listed, custom, _ = self.mine(self.user_cookie)
        self.assertEqual([theme["id"] for theme in listed], ["one", "two"])
        self.assertFalse(custom)

        # Their own list is theirs; colors come back in lower case.
        status, reply = self.post(self.user_cookie, "/api/account/themes", {"themes": theme_list("mine"), "theme_id": "mine"})
        self.assertEqual(status, 200, reply)
        listed, custom, theme_id = self.mine(self.user_cookie)
        self.assertEqual((len(listed), custom, theme_id), (1, True, "mine"))
        self.assertEqual(listed[0]["accent"], "#1f5fd6")

        # Later defaults no longer reach them.
        self.post(self.owner_cookie, "/api/admin/theme-defaults", {"themes": theme_list("three")})
        self.assertEqual(self.mine(self.user_cookie)[0][0]["id"], "mine")

        # Picking keeps the list.
        self.assertEqual(self.post(self.user_cookie, "/api/account/theme", {"theme_id": "other"})[0], 200)
        listed, _, theme_id = self.mine(self.user_cookie)
        self.assertEqual((len(listed), theme_id), (1, "other"))

        # null goes back to the defaults, and null defaults to the built-in ones.
        self.post(self.user_cookie, "/api/account/themes", {"themes": None})
        listed, custom, _ = self.mine(self.user_cookie)
        self.assertEqual((listed[0]["id"], custom), ("three", False))
        self.post(self.owner_cookie, "/api/admin/theme-defaults", {"themes": None})
        self.assertIsNone(self.mine(self.user_cookie)[0])

    def test_lists_keep_the_built_ins_they_have_seen(self) -> None:
        """A saved list keeps which built-in themes it has seen, so theme.js can
        add the newer ones; going back to the defaults (or the built-ins) drops it."""
        def seen(cookie: str, path: str, key: str) -> object:
            status, reply = self.call("GET", path, cookie=cookie)
            self.assertEqual(status, 200, reply)
            return reply[key]

        # A list saved without builtins: 0.
        self.post(self.user_cookie, "/api/account/themes", {"themes": theme_list("mine")})
        self.assertEqual(seen(self.user_cookie, "/api/me", "themes_builtins"), 0)
        status, reply = self.post(self.user_cookie, "/api/account/themes", {"themes": theme_list("mine"), "builtins": 3})
        self.assertEqual((status, reply["themes_builtins"]), (200, 3), reply)
        self.assertEqual(seen(self.user_cookie, "/api/me", "themes_builtins"), 3)

        # The admin's defaults keep their own, which those following them see.
        status, reply = self.post(self.owner_cookie, "/api/admin/theme-defaults", {"themes": theme_list("one"), "builtins": 2})
        self.assertEqual((status, reply["builtins"]), (200, 2), reply)
        self.assertEqual(seen(self.owner_cookie, "/api/admin/theme-defaults", "builtins"), 2)
        self.post(self.user_cookie, "/api/account/themes", {"themes": None})
        self.assertEqual(seen(self.user_cookie, "/api/me", "themes_builtins"), 2)

        # Back to the built-in themes: nothing seen.
        self.post(self.owner_cookie, "/api/admin/theme-defaults", {"themes": None})
        self.assertEqual(seen(self.owner_cookie, "/api/admin/theme-defaults", "builtins"), 0)

        # Out of range is refused.
        for bad in (-1, 1001):
            self.assertEqual(self.post(self.user_cookie, "/api/account/themes", {"themes": theme_list("mine"), "builtins": bad})[0], 400)

    def test_defaults_are_for_admins(self) -> None:
        self.assertNotEqual(self.call("GET", "/api/admin/theme-defaults", cookie=self.user_cookie)[0], 200)
        self.assertNotEqual(self.post(self.user_cookie, "/api/admin/theme-defaults", {"themes": theme_list("x")})[0], 200)

    def test_they_need_the_csrf_token(self) -> None:
        self.assertEqual(self.post(self.user_cookie, "/api/account/themes", {"themes": theme_list("x")}, csrf=False)[0], 403)
        self.assertFalse(self.mine(self.user_cookie)[1])

    def test_bad_shapes_are_refused(self) -> None:
        good = theme_list("a")[0]
        for themes in (
            [],
            "a",
            [dict(good, id="Has Space")],
            [good, good],
            [dict(good, name="  ")],
            [dict(good, mode="dim")],
            [dict(good, accent="red")],
            [dict(good, surface="#fff")],
            [dict(good, overrides={"glow": "#000000"})],
            [dict(good, overrides={"link": "blue"})],
            [dict(good, button={"shape": "blob"})],
            [dict(good, button={"depth": "deep"})],
            [dict(good, button={"glow": "on"})],
            [dict(good, button={"shape": "Pill"})],
            [dict(good, button="pill")],
            [dict(good, dark={"accent": "gold", "second": "#ffffff"})],
            [dict(good, dark={"accent": "#000000", "second": "#ffffff", "overrides": {"glow": "#000000"}})],
            [dict(good, dark="gold")],
        ):
            status, reply = self.post(self.user_cookie, "/api/account/themes", {"themes": themes})
            self.assertEqual(status, 400, (themes, reply))
        self.assertFalse(self.mine(self.user_cookie)[1])

        # Overrides by name are kept.
        status, reply = self.post(self.user_cookie, "/api/account/themes",
                                  {"themes": [dict(good, overrides={"link": "#ABCDEF", "infoBorder": "#000000"})]})
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.mine(self.user_cookie)[0][0]["overrides"], {"link": "#abcdef", "infoBorder": "#000000"})

        # A button style, and a button variant's color, are kept; an empty
        # button is the default and is not stored. A choice is one of the
        # Theme schema's, as written there.
        styled = dict(good, overrides={"btnDanger": "#AA0000", "btnWarningFg": "#000000"},
                      button={"shape": "pill", "depth": "glossy"})
        plain = dict(theme_list("b")[0], button={})
        status, reply = self.post(self.user_cookie, "/api/account/themes", {"themes": [styled, plain]})
        self.assertEqual(status, 200, reply)
        listed = self.mine(self.user_cookie)[0]
        self.assertEqual(listed[0]["button"], {"shape": "pill", "depth": "glossy"})
        self.assertEqual(listed[0]["overrides"]["btnDanger"], "#aa0000")
        self.assertNotIn("button", listed[1])

        # A light theme keeps its dark colors (switching mode swaps them in);
        # colors kept for the mode already in use mean nothing and are dropped.
        both = dict(good, dark={"accent": "#CBA052", "second": "#F8E08E", "background": "#101820",
                                "overrides": {"link": "#FFFFFF"}},
                    light={"accent": "#000000", "second": "#000000"})
        status, reply = self.post(self.user_cookie, "/api/account/themes", {"themes": [both]})
        self.assertEqual(status, 200, reply)
        listed = self.mine(self.user_cookie)[0]
        self.assertEqual(listed[0]["dark"], {"accent": "#cba052", "second": "#f8e08e", "background": "#101820",
                                             "overrides": {"link": "#ffffff"}})
        self.assertNotIn("light", listed[0])

    def test_an_admin_gives_an_account_a_theme(self) -> None:
        """ProjectPortal's shared theme: one theme onto the list the account
        sees, replacing the same id, made its pick."""
        path = f"/api/admin/users/{self.user.id}/theme"

        def give(theme_id: str, accent: str = "#aa0000") -> tuple[int, object]:
            theme = {"id": theme_id, "name": theme_id, "mode": "dark", "accent": accent, "second": "#0b7a75"}
            return self.post(self.owner_cookie, path, {"theme": theme})

        def builtins() -> object:
            return self.call("GET", "/api/me", cookie=self.user_cookie)[1]["themes_builtins"]

        # Following the built-in themes: the one theme, and every built-in joins it in the browser.
        status, reply = give("shared", "#AA0000")
        self.assertEqual((status, reply), (200, {"ok": True, "theme_id": "shared"}))
        listed, custom, theme_id = self.mine(self.user_cookie)
        self.assertEqual(([theme["id"] for theme in listed], custom, theme_id, builtins()), (["shared"], True, "shared", -1))
        self.assertEqual(listed[0]["accent"], "#aa0000")

        # Their own list: the same id is replaced in place, a new one goes at the end.
        self.post(self.user_cookie, "/api/account/themes", {"themes": theme_list("a", "shared", "b"), "theme_id": "a", "builtins": 3})
        give("shared", "#00aa00")
        listed, _, theme_id = self.mine(self.user_cookie)
        self.assertEqual(([theme["id"] for theme in listed], theme_id, builtins()), (["a", "shared", "b"], "shared", 3))
        self.assertEqual(listed[1]["accent"], "#00aa00")
        give("new")
        self.assertEqual([theme["id"] for theme in self.mine(self.user_cookie)[0]], ["a", "shared", "b", "new"])

        # Following the admin's defaults: those, plus the theme, become theirs.
        self.post(self.user_cookie, "/api/account/themes", {"themes": None})
        self.post(self.owner_cookie, "/api/admin/theme-defaults", {"themes": theme_list("d1", "d2"), "builtins": 2})
        give("shared")
        listed, custom, _ = self.mine(self.user_cookie)
        self.assertEqual(([theme["id"] for theme in listed], custom, builtins()), (["d1", "d2", "shared"], True, 2))

        # At most 40; replacing one in a full list still works.
        self.post(self.user_cookie, "/api/account/themes", {"themes": theme_list(*(f"t{index}" for index in range(40)))})
        self.assertEqual(give("one-more")[0], 400)
        self.assertEqual(give("t5")[0], 200)

        # A bad theme is refused like on POST /api/account/themes; a missing account is 404.
        self.assertEqual(give("Bad Id")[0], 400)
        self.assertEqual(give("x", "red")[0], 400)
        self.assertEqual(self.post(self.owner_cookie, "/api/admin/users/99999/theme", {"theme": theme_list("x")[0]})[0], 404)

        # Not for ordinary users.
        self.assertEqual(self.post(self.user_cookie, f"/api/admin/users/{self.owner.id}/theme", {"theme": theme_list("x")[0]})[0], 403)
