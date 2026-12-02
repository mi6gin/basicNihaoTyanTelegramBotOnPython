from aiogram import Router

from nihao_tyan.telegram.handlers import admin, broadcast, language, main_menu, support

router = Router(name="handlers")
router.include_routers(main_menu.router, language.router, admin.router, broadcast.router, support.router)
