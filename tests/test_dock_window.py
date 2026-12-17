"""Testes do lançador leve: navegador padrão + ícone na bandeja do sistema."""
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, '.')
import dock_window


class DockLauncherTests(unittest.TestCase):
    def test_abrir_no_navegador_usa_navegador_padrao_e_porta_ativa(self):
        with mock.patch.dict(os.environ, {'RNP_PORT': '4444'}), \
             mock.patch.object(dock_window.webbrowser, 'open', return_value=True) as wb:
            ok = dock_window.abrir_no_navegador()
        self.assertTrue(ok)
        wb.assert_called_once_with('http://127.0.0.1:4444/control', new=2)

    def test_launch_app_window_abre_navegador_e_chama_ao_fechar_ao_encerrar(self):
        fechou = []
        with mock.patch.object(dock_window, 'abrir_no_navegador') as abrir, \
             mock.patch.object(dock_window, '_run_win32_tray', side_effect=lambda u, ao_fechar=None: ao_fechar and ao_fechar()):
            dock_window.launch_app_window(ao_fechar=lambda: fechou.append(True))
        abrir.assert_called_once()
        self.assertEqual(fechou, [True])

    def test_fechar_janela_ativa_libera_espera_em_modo_sem_win32(self):
        fechou = []
        with mock.patch.object(dock_window, 'abrir_no_navegador'), \
             mock.patch.object(dock_window.sys, 'platform', 'linux'):
            t = threading.Thread(target=dock_window.launch_app_window, kwargs={'ao_fechar': lambda: fechou.append(True)})
            t.start()
            dock_window.fechar_janela_ativa()
            t.join(timeout=3)
        self.assertFalse(t.is_alive())
        self.assertEqual(fechou, [True])

    def test_main_quando_servidor_ja_rodava_apenas_abre_navegador(self):
        import app
        with mock.patch.object(app, 'is_server_running', return_value=True), \
             mock.patch.object(app, 'start_server', return_value=True), \
             mock.patch.object(app.dock_window, 'abrir_no_navegador') as abrir, \
             mock.patch.object(app.dock_window, 'launch_app_window') as tray:
            app.main()
        abrir.assert_called_once()
        tray.assert_not_called()


class FecharJanelaEncerraServicoTests(unittest.TestCase):
    def test_fechar_janela_encerra_servico_iniciado_pelo_app(self):
        import app
        app.SERVIDOR_INICIADO_PELO_APP = True
        with mock.patch.object(app, 'stop_server_api') as stop:
            app.parar_servidor_ao_fechar()
        stop.assert_called_once()

    def test_fechar_janela_nao_mata_servico_de_terceiros(self):
        import app
        app.SERVIDOR_INICIADO_PELO_APP = False
        with mock.patch.object(app, 'stop_server_api') as stop:
            app.parar_servidor_ao_fechar()
        stop.assert_not_called()


if __name__ == '__main__':
    unittest.main()
