# Grove UV Sensor 1개 / Raspberry Pi Pico 2 W / MicroPython
# 원본의 AP 접속, 버튼 배치, SVG 그래프, CSV 다운로드 방식을 유지한 UV 버전.
#
# 연결: Seeed Grove Shield for Pi Pico의 A0 = GP26(ADC0).
# 확장 보드의 3.3V/5V 전원 선택 스위치는 3.3V로 설정합니다.
# 다른 확장 보드를 사용하면 A0의 실제 GPIO를 확인하고 UV_ADC_PIN을 바꾸세요.
#
# 실행: 이 파일을 Pico에 main.py로 저장한 뒤 실행합니다.
# Wi-Fi 연결 재시도용 설정: 이름 Pico-UV-NEW / 비밀번호 pico12345.
# 이 버전은 아래의 ssid/password를 사용하며 기존 secrets.py를 읽지 않습니다.
# 새 이름으로 연결해 컴퓨터에 저장된 예전 연결 설정의 영향을 줄입니다.
# HTTP 수정판: 여러 연결을 동시에 처리하고, /ping에서 간단한 접속 확인을 합니다.
# 컴퓨터/휴대폰을 이 Wi-Fi에 연결하고 Shell에 출력된 http://주소로 접속하세요.
# 웹페이지가 이 파일 안에 있으므로 별도의 index.html은 필요 없습니다.
# 측정 멈춤 후 다시 시작하면 경과시간을 이어갑니다. 전원을 다시 켜면 시간은
# 0부터 시작하고 CSV는 유지되므로, 새 실험은 기존 파일 다운로드/삭제 후 시작하세요.
#
# 측정값: 32회 평균 ADC 값과 3.3V 기준으로 환산한 센서 출력 전압(mV).
# ADC는 연결 유무를 자동 확인할 수 없습니다. 0 또는 낮은 값도 가능합니다.
# 전압은 표준 UV 지수(UVI)가 아닙니다. UVI 환산에는 별도 보정이 필요합니다.
# 참고: https://wiki.seeedstudio.com/Grove-UV_Sensor/
#       https://wiki.seeedstudio.com/Grove-Starter-Kit-for-Raspberry-Pi-Pico/
#       https://docs.micropython.org/en/v1.26.0/rp2/quickref.html

import gc
import os
import time
import network
try:
    import asyncio
except ImportError:
    import uasyncio as asyncio
from array import array
from machine import ADC, Pin

# Wi-Fi 설정은 이 두 줄에서만 변경합니다.
ssid = 'Pico-UV-NEW'
password = 'pico12345'

# 사용자가 조정할 설정
UV_ADC_PIN = 26                  # Seeed Pico용 Grove 확장 보드의 A0
ADC_REFERENCE_V = 3.3            # 명목 기준 전압. 정밀 측정은 기준 전압 보정 필요.
ADC_SAMPLES = 32                 # 측정값 한 개에 사용할 ADC 읽기 횟수
period_sensing_ms = 1000         # 약 1초마다 측정
MAX_POINTS = 200                 # 화면에 표시할 최근 데이터 수
csv_file_name_ext = 'data-uv-1.csv'
csv_file_head = 'time,elapsed_s,adc_mean,voltage_mV'
HTTP_REQUEST_TIMEOUT_S = 10
HTTP_SEND_TIMEOUT_S = 10
HTTP_MAX_CLIENTS = 8
HTTP_HEADER_LIMIT = 4096
HTTP_BODY_LIMIT = 1024

led_pico = Pin('LED', Pin.OUT)
led_pico.off()
uv_sensor = ADC(Pin(UV_ADC_PIN))


def escape_html(value):
    return str(value).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')


def format_elapsed(milliseconds):
    seconds = milliseconds // 1000
    return '%02d:%02d:%02d' % (seconds // 3600, (seconds // 60) % 60, seconds % 60)


class SensorData:
    """원본과 같이 최근 200개를 보관하는 순환 배열. 단위는 mV."""

    def __init__(self):
        self.data_float = array('f', [0.0] * MAX_POINTS)
        self.clear()

    def clear(self):
        self.num_of_data = 0
        self.index_of_last = -1

    def add(self, value):
        self.index_of_last = (self.index_of_last + 1) % MAX_POINTS
        self.data_float[self.index_of_last] = value
        self.num_of_data = min(self.num_of_data + 1, MAX_POINTS)

    def ordered_values(self):
        start = (self.index_of_last - self.num_of_data + 1) % MAX_POINTS
        return [self.data_float[(start + i) % MAX_POINTS] for i in range(self.num_of_data)]


class UVLogger:
    def __init__(self):
        self.history = SensorData()
        self.sensing_on = False
        self.ever_started = False
        self.elapsed_ms = 0
        self.last_clock_ms = time.ticks_ms()
        self.next_sample_ms = self.last_clock_ms
        self.last_adc = None
        self.last_mv = None
        self.notice = ''
        self.active_downloads = 0
        self.ensure_csv()

    def ensure_csv(self):
        try:
            size = os.stat(csv_file_name_ext)[6]
        except OSError as error:
            if error.args and error.args[0] != 2:   # ENOENT 이외의 오류는 숨기지 않음
                raise
            size = 0
        if size == 0:
            with open(csv_file_name_ext, 'w') as csvfile:
                csvfile.write(csv_file_head + '\n')

    def update_clock(self):
        now = time.ticks_ms()
        if self.sensing_on:
            self.elapsed_ms += max(0, time.ticks_diff(now, self.last_clock_ms))
        self.last_clock_ms = now
        return now

    def start(self):
        if not self.sensing_on:
            self.ensure_csv()
            self.update_clock()
            self.sensing_on = True
            self.ever_started = True
            self.next_sample_ms = time.ticks_ms()
            self.notice = ''

    def stop(self):
        self.update_clock()
        self.sensing_on = False

    def delete_csv(self):
        if self.sensing_on:
            self.notice = '측정을 먼저 멈춘 뒤 기존 데이터를 삭제해 주세요.'
            return
        if self.active_downloads:
            self.notice = 'CSV 다운로드가 끝난 뒤 기존 데이터를 삭제해 주세요.'
            return
        with open(csv_file_name_ext, 'w') as csvfile:
            csvfile.write(csv_file_head + '\n')
        self.history.clear()
        self.last_adc = None
        self.last_mv = None
        self.elapsed_ms = 0
        self.last_clock_ms = time.ticks_ms()
        self.ever_started = False
        self.notice = '기존 데이터를 삭제했습니다.'

    def sample_if_due(self):
        now = self.update_clock()
        if not self.sensing_on or time.ticks_diff(now, self.next_sample_ms) < 0:
            return
        # 통신이 지연되어도 과거 시점의 가짜 샘플을 연속 생성하지 않습니다.
        self.next_sample_ms = time.ticks_add(now, period_sensing_ms)
        try:
            total = 0
            for _ in range(ADC_SAMPLES):
                total += uv_sensor.read_u16()
                time.sleep_ms(1)
            adc_mean = total / ADC_SAMPLES
            voltage_mv = adc_mean * ADC_REFERENCE_V * 1000.0 / 65535.0
            self.update_clock()
            row = '%s,%.3f,%.1f,%.2f\n' % (
                format_elapsed(self.elapsed_ms), self.elapsed_ms / 1000.0,
                adc_mean, voltage_mv)
            with open(csv_file_name_ext, 'a') as csvfile:
                csvfile.write(row)
            self.last_adc = adc_mean
            self.last_mv = voltage_mv
            self.history.add(voltage_mv)
        except Exception as error:
            self.stop()
            self.notice = '측정 또는 CSV 저장 오류로 멈췄습니다. Thonny Shell을 확인해 주세요.'
            print('UV measurement / CSV error:', error)

    def status_text(self):
        if self.sensing_on:
            return '측정 중'
        if self.ever_started:
            return '측정 멈춤'
        return '초기화 완료'


# 원본과 같은 버튼 순서 및 기본 HTML 형태
html_0 = '''<!DOCTYPE html>
<html lang="ko">
<head>
  <title>Pico W 서버 - UV 센서</title>
  <meta charset="utf-8">
  <meta http-equiv="Refresh" content="5;URL=./value_send">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <link rel="icon" href="data:,">
</head>
<body style="font-size:1.0em">
  <h2> UV 센서 1개 </h2>
  <div style="font-size:small; color:green;">
    <form action="./delete_csv" method="POST">
      <input style="font-size:1.2em" type="submit" value="기존 데이터 삭제" onclick="return confirm('정말로 삭제하시겠습니까?');">
    </form>
    <br>
    <form action="./sensing_on" method="POST">
      <input style="font-size:1.2em" type="submit" value="측정 시작">
    </form>
    <br>
    <form action="./value_send" method="POST">
      <input style="font-size:1.2em" type="submit" value="측정값 확인">
    </form>
    <br>
'''

html_1 = '''
    <form action="./%s" method="GET">
      <input style="font-size:1.2em" type="submit" value=" %s 파일 다운로드(항상 가능)">
    </form>
    <p>※ 화면 갱신이 멈추면 '측정값 확인'을 눌러 주세요.</p>
    <br>
    <form action="./sensing_off" method="POST">
      <input style="font-size:1.2em" type="submit" value="측정 멈춤" onclick="return confirm('정말로 중지하시겠습니까?');">
    </form>
    <p style="font-size:1.1em">현재 상태: %s</p>
    <p style="font-size:1.1em; color:red;">UV 센서 출력(A0) = %s [mV]</p>
    <p style="font-size:1.1em; color:blue;">ADC 평균값(A0) = %s [0~65535]</p>
    <p style="font-size:1.1em; color:black;">측정 경과 시간: %s</p>
    %s
    <p>※ 그래프는 가장 최근에 측정한 200개 데이터만 표시됩니다.</p>
'''

html_svg_start = '''
    <svg xmlns="http://www.w3.org/2000/svg" class="plt" width="400" height="240"
         viewBox="0 0 500 300" style="max-width:100%; height:auto;"
         role="img" aria-label="UV 센서 출력 전압 그래프. 왼쪽 축은 mV, 오른쪽 축은 ADC 값입니다.">
      <style>
        .plt {stroke-linecap:round; stroke-linejoin:round; font-family:Arial,sans-serif; font-size:13px;}
        .plt_text {fill:orangered;}
        .plt_text2 {fill:deepskyblue;}
        .plt_grid {stroke:gray; stroke-width:0.5;}
      </style>
      <rect width="500" height="300" fill="#262626"/>
      <text class="plt_text" x="7" y="18">mV</text>
      <text class="plt_text2" x="451" y="18">ADC</text>
'''

html_end = '''
    </svg>
    <p>왼쪽 축: 전압(mV) · 오른쪽 축: ADC 값<br>
    센서 1개의 값을 두 단위로 표시하며, 곡선은 하나입니다.</p>
    <p>Grove UV Sensor (GUVA-S12D) · A0<br>
    약 1초마다 32회 평균 측정 / 화면은 5초마다 새로고침<br>
    측정값은 센서 출력 전압입니다. UV 지수 환산에는 별도 보정이 필요합니다.</p>
  </div>
</body>
</html>
'''


def make_graph(history):
    values = history.ordered_values()
    if values:
        minimum = min(values)
        maximum = max(values)
    else:
        minimum = maximum = 0.0
    # 일정한 값이나 0에서도 그래프 범위를 확보하고 음수 눈금은 피합니다.
    span = max(20.0, (maximum - minimum) * 1.1)
    center = (minimum + maximum) / 2.0
    lower = max(0.0, center - span / 2.0)
    upper = min(ADC_REFERENCE_V * 1000.0, lower + span)
    lower = max(0.0, upper - span)
    span = upper - lower
    parts = [html_svg_start]
    for y in (225, 150, 75):
        mv = lower + (290.0 - y) * span / 280.0
        adc = mv * 65535.0 / (ADC_REFERENCE_V * 1000.0)
        parts.append('<line class="plt_grid" x1="70" x2="450" y1="%d" y2="%d"/>' % (y, y))
        parts.append('<text class="plt_text" x="7" y="%d">%.1f</text>' % (y, mv))
        parts.append('<text class="plt_text2" x="451" y="%d">%.0f</text>' % (y, adc))
    if values:
        path = []
        for index, value in enumerate(values):
            x = 70.0 + index * 380.0 / (MAX_POINTS - 1)
            y = 290.0 - (value - lower) * 280.0 / span
            path.append('%s %.1f %.1f' % ('M' if index == 0 else 'L', x, y))
        parts.append('<path d="%s" fill="none" stroke="orangered" stroke-width="2"/>' % ' '.join(path))
        parts.append('<circle cx="%.1f" cy="%.1f" r="3" fill="orangered"/>' % (x, y))
    return ''.join(parts)


def make_page(logger):
    voltage_str = '--' if logger.last_mv is None else '%.2f' % logger.last_mv
    adc_str = '--' if logger.last_adc is None else '%.1f' % logger.last_adc
    notice = '<p style="color:#9a3d00">%s</p>' % escape_html(logger.notice) if logger.notice else ''
    return html_0 + (html_1 % (
        csv_file_name_ext, csv_file_name_ext, logger.status_text(),
        voltage_str, adc_str, format_elapsed(logger.elapsed_ms), notice
    )) + make_graph(logger.history) + html_end


class HTTPRequestError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


async def close_stream(writer):
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 1)
    except (OSError, asyncio.TimeoutError):
        pass


async def write_bytes(writer, data):
    # 작은 단위로 전송하고 대기 중에는 다른 연결/측정 작업을 실행합니다.
    for start in range(0, len(data), 512):
        writer.write(data[start:start + 512])
        await asyncio.wait_for(writer.drain(), HTTP_SEND_TIMEOUT_S)


async def send_response(writer, state, status, body=b'', content_type='text/plain; charset=utf-8', extra_headers=''):
    if isinstance(body, str):
        body = body.encode('utf-8')
    header = ('HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n'
              'Connection: close\r\nCache-Control: no-store\r\n%s\r\n') % (
                  status, content_type, len(body), extra_headers)
    state['response_started'] = True
    await write_bytes(writer, header.encode('utf-8'))
    await write_bytes(writer, body)
    return status


async def send_csv(writer, state, logger):
    # 전송 중 다른 사용자가 파일을 삭제하지 못하게 하고, 측정값 추가는 허용합니다.
    logger.active_downloads += 1
    try:
        logger.ensure_csv()
        remaining = os.stat(csv_file_name_ext)[6]
        header = ('HTTP/1.1 200 OK\r\nContent-Type: text/csv; charset=utf-8\r\n'
                  'Content-Disposition: attachment; filename="%s"\r\n'
                  'Content-Length: %d\r\nConnection: close\r\nCache-Control: no-store\r\n\r\n') % (
                      csv_file_name_ext, remaining)
        with open(csv_file_name_ext, 'rb') as csvfile:
            state['response_started'] = True
            await write_bytes(writer, header.encode('utf-8'))
            while remaining:
                chunk = csvfile.read(min(512, remaining))
                if not chunk:
                    raise OSError('CSV file ended before the expected size')
                await write_bytes(writer, chunk)
                remaining -= len(chunk)
        return '200 OK'
    finally:
        logger.active_downloads -= 1


async def read_request(reader, state):
    request = b''
    header_end = -1
    while header_end < 0:
        chunk = await reader.read(512)
        if not chunk:
            return None
        request += chunk
        state['received'] += len(chunk)
        if request.startswith(b'\x16\x03'):
            raise HTTPRequestError('400 Bad Request', 'Use http:// for this Pico server.')
        header_end = request.find(b'\r\n\r\n')
        if (header_end < 0 and len(request) > HTTP_HEADER_LIMIT) or header_end + 4 > HTTP_HEADER_LIMIT:
            raise HTTPRequestError('431 Request Header Fields Too Large', 'Request headers too large')

    lines = request[:header_end].split(b'\r\n')
    first_line = lines[0].split()
    if len(first_line) != 3 or first_line[2] not in (b'HTTP/1.0', b'HTTP/1.1'):
        raise HTTPRequestError('400 Bad Request', 'Invalid HTTP request line')
    method, path = first_line[0], first_line[1].split(b'?', 1)[0]
    if not path.startswith(b'/'):
        raise HTTPRequestError('400 Bad Request', 'Use a local path starting with /')

    content_length = None
    for line in lines[1:]:
        if b':' not in line:
            raise HTTPRequestError('400 Bad Request', 'Invalid request header')
        name, value = line.split(b':', 1)
        name, value = name.strip().lower(), value.strip()
        if name == b'transfer-encoding':
            raise HTTPRequestError('400 Bad Request', 'Chunked request bodies are not supported')
        if name == b'content-length':
            try:
                length = int(value)
            except ValueError:
                raise HTTPRequestError('400 Bad Request', 'Invalid Content-Length')
            if length < 0 or (content_length is not None and length != content_length):
                raise HTTPRequestError('400 Bad Request', 'Invalid Content-Length')
            content_length = length
    content_length = content_length or 0
    if content_length > HTTP_BODY_LIMIT:
        raise HTTPRequestError('413 Payload Too Large', 'Request body too large')
    # POST 본문까지 읽어 연결 종료 시 미수신 데이터가 남지 않게 합니다.
    missing = content_length - (len(request) - header_end - 4)
    if missing > 0:
        state['phase'] = '요청 본문 수신'
    while missing > 0:
        chunk = await reader.read(min(512, missing))
        if not chunk:
            raise HTTPRequestError('400 Bad Request', 'Incomplete request body')
        state['received'] += len(chunk)
        missing -= len(chunk)
    return method, path


async def dispatch_request(writer, state, logger, method, path):
    if method not in (b'GET', b'POST'):
        return await send_response(writer, state, '405 Method Not Allowed', 'Use GET or POST', extra_headers='Allow: GET, POST\r\n')
    actions = (b'/sensing_on', b'/sensing_off', b'/delete_csv')
    if path in actions:
        if method != b'POST':
            return await send_response(writer, state, '405 Method Not Allowed', 'Use the page buttons', extra_headers='Allow: POST\r\n')
        try:
            if path == b'/sensing_on':
                logger.start()
            elif path == b'/sensing_off':
                logger.stop()
                logger.notice = ''
            else:
                logger.delete_csv()
        except OSError as error:
            logger.stop()
            logger.notice = 'CSV 파일 처리 오류입니다. Thonny Shell을 확인해 주세요.'
            print('CSV error:', error)
        return await send_response(writer, state, '303 See Other', extra_headers='Location: /value_send\r\n')
    if path == b'/ping':
        return await send_response(writer, state, '200 OK', b'PICO UV HTTP OK\n')
    if path == ('/' + csv_file_name_ext).encode('utf-8'):
        return await send_csv(writer, state, logger)
    if path in (b'/', b'/value_send'):
        return await send_response(writer, state, '200 OK', make_page(logger), 'text/html; charset=utf-8')
    if path == b'/favicon.ico':
        return await send_response(writer, state, '204 No Content')
    return await send_response(writer, state, '404 Not Found', 'Page not found. Open /')


class UVHTTPServer:
    def __init__(self, logger):
        self.logger = logger
        self.clients = []
        self.listener = None
        self.next_id = 0

    async def handle_client(self, reader, writer):
        if len(self.clients) >= HTTP_MAX_CLIENTS:
            print('HTTP 연결 대기: 동시 연결 한도에 도달했습니다.')
            await close_stream(writer)
            return
        self.clients.append(writer)
        self.next_id += 1
        connection_id = self.next_id
        state = {'received': 0, 'phase': '요청 헤더 수신', 'response_started': False}
        print('HTTP 연결 #%d' % connection_id)
        try:
            request = await asyncio.wait_for(read_request(reader, state), HTTP_REQUEST_TIMEOUT_S)
            if request is None:
                return
            method, path = request
            print('HTTP 요청 #%d:' % connection_id, method, path[:80])
            state['phase'] = '응답 전송'
            status = await dispatch_request(writer, state, self.logger, method, path)
            print('HTTP 응답 #%d:' % connection_id, status)
        except HTTPRequestError as error:
            print('HTTP 요청 오류 #%d:' % connection_id, error.message)
            try:
                await send_response(writer, state, error.status, error.message)
            except (OSError, asyncio.TimeoutError):
                pass
        except asyncio.TimeoutError:
            print('HTTP 시간 초과 #%d: %s, 수신 %d바이트' % (
                connection_id, state['phase'], state['received']))
        except OSError as error:
            print('HTTP 통신 오류 #%d (%s):' % (connection_id, state['phase']), error)
        except Exception as error:
            print('HTTP 처리 오류 #%d (%s):' % (connection_id, state['phase']), error)
            if not state['response_started']:
                try:
                    await send_response(writer, state, '500 Internal Server Error', 'Check the Thonny Shell log')
                except (OSError, asyncio.TimeoutError):
                    pass
        finally:
            await close_stream(writer)
            if writer in self.clients:
                self.clients.remove(writer)
            gc.collect()

    async def close(self):
        listener = self.listener
        self.listener = None
        if listener is not None:
            listener.close()
        for writer in list(self.clients):
            await close_stream(writer)
        if listener is not None:
            try:
                await asyncio.wait_for(listener.wait_closed(), 1)
            except (OSError, asyncio.TimeoutError):
                pass


def start_access_point():
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode('utf-8')) <= 32:
        raise ValueError('Wi-Fi 이름은 UTF-8 기준 1~32바이트로 설정하세요.')
    if not isinstance(password, str) or not 8 <= len(password.encode('utf-8')) <= 63:
        raise ValueError('Wi-Fi 비밀번호를 8~63바이트로 설정하세요.')
    try:
        ap_interface = network.WLAN.IF_AP
    except AttributeError:
        ap_interface = network.AP_IF
    ap = network.WLAN(ap_interface)
    ap.active(False)
    time.sleep_ms(200)
    try:
        # MicroPython 버전에 따라 key 또는 password 이름을 사용합니다.
        try:
            ap.config(ssid=ssid, key=password)
        except (TypeError, ValueError):
            ap.config(ssid=ssid, password=password)
        ap.active(True)
        started = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), started) < 10000:
            if ap.active():
                ip_address = ap.ifconfig()[0]
                if ip_address and ip_address != '0.0.0.0':
                    return ap, ip_address
            time.sleep_ms(100)
        raise RuntimeError('Wi-Fi AP 시작에 실패했습니다. Pico를 재시작해 주세요.')
    except Exception:
        ap.active(False)
        raise


async def run_web_server(web, logger, ap, ip_address):
    web.listener = await asyncio.start_server(web.handle_client, '0.0.0.0', 80, backlog=5)
    led_pico.on()
    print('UV 센서 웹 서버 준비 완료 - HTTP 수정판 3')
    print('Wi-Fi 이름:', ssid)
    print('연결 확인 주소: http://' + ip_address + '/ping')
    print('UV 측정 화면: http://' + ip_address + '/')
    print('주소는 http:// 로 시작합니다.')
    print('A0 / GP%d, 약 1초마다 측정, 화면 5초마다 갱신' % UV_ADC_PIN)
    print('Thonny의 정지 버튼을 누르면 Wi-Fi도 꺼집니다.')
    wifi_was_connected = False
    last_wifi_check = time.ticks_ms()
    try:
        while True:
            logger.sample_if_due()
            now = time.ticks_ms()
            if time.ticks_diff(now, last_wifi_check) >= 1000:
                last_wifi_check = now
                wifi_connected = ap.isconnected()
                if wifi_connected != wifi_was_connected:
                    if wifi_connected:
                        print('Wi-Fi 연결 확인: 피코에 기기가 연결되었습니다.')
                    else:
                        print('Wi-Fi 연결 끊김: 현재 연결된 기기가 없습니다.')
                    wifi_was_connected = wifi_connected
            await asyncio.sleep_ms(20)
    finally:
        await web.close()


def main():
    logger = UVLogger()
    web = UVHTTPServer(logger)
    ap = None
    try:
        ap, ip_address = start_access_point()
        asyncio.run(run_web_server(web, logger, ap, ip_address))
    except KeyboardInterrupt:
        print('웹 서버를 종료했습니다.')
    finally:
        logger.stop()
        if web.listener is not None:
            web.listener.close()
        if ap is not None:
            ap.active(False)
        led_pico.off()
        asyncio.new_event_loop()
        gc.collect()


if __name__ == '__main__':
    main()
