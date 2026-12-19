from typing import Dict, Any
from config.logger import setup_logging
from core.utils import tts, llm, intent, memory, vad, asr

TAG = __name__
logger = setup_logging()


def initialize_modules(
    logger,
    config: Dict[str, Any],
    init_vad=False,
    init_asr=False,
    init_llm=False,
    init_tts=False,
    init_memory=False,
    init_intent=False,
) -> Dict[str, Any]:
    """
    初始化所有模块组件

    Args:
        config: 配置字典

    Returns:
        Dict[str, Any]: 包含所有初始化后的模块的字典
    """
    modules = {}

    # 初始化TTS模块
    if init_tts:
        select_tts_module = config["selected_module"]["TTS"]
        modules["tts"] = initialize_tts(config)
        logger.bind(tag=TAG).info(f"初始化组件: tts成功 {select_tts_module}")

    # 初始化LLM模块
    if init_llm:
        select_llm_module = config["selected_module"]["LLM"]
        llm_type = (
            select_llm_module
            if "type" not in config["LLM"][select_llm_module]
            else config["LLM"][select_llm_module]["type"]
        )
        if llm_type == "fallback":
            # fallback 类型需要整个 LLM 配置段，才能按名字解析主模型和备用模型
            modules["llm"] = llm.create_instance(
                llm_type,
                config["LLM"],
                config["LLM"][select_llm_module],
            )
        else:
            modules["llm"] = llm.create_instance(
                llm_type,
                config["LLM"][select_llm_module],
            )
        logger.bind(tag=TAG).info(f"初始化组件: llm成功 {select_llm_module}")

    # 初始化Intent模块
    if init_intent:
        select_intent_module = config["selected_module"]["Intent"]
        intent_type = (
            select_intent_module
            if "type" not in config["Intent"][select_intent_module]
            else config["Intent"][select_intent_module]["type"]
        )
        modules["intent"] = intent.create_instance(
            intent_type,
            config["Intent"][select_intent_module],
        )
        logger.bind(tag=TAG).info(f"初始化组件: intent成功 {select_intent_module}")

    # 初始化Memory模块
    if init_memory:
        select_memory_module = config["selected_module"]["Memory"]
        memory_type = (
            select_memory_module
            if "type" not in config["Memory"][select_memory_module]
            else config["Memory"][select_memory_module]["type"]
        )
        modules["memory"] = memory.create_instance(
            memory_type,
            config["Memory"][select_memory_module],
            config.get("summaryMemory", None),
        )
        logger.bind(tag=TAG).info(f"初始化组件: memory成功 {select_memory_module}")

    # 初始化VAD模块
    if init_vad:
        select_vad_module = config["selected_module"]["VAD"]
        vad_type = (
            select_vad_module
            if "type" not in config["VAD"][select_vad_module]
            else config["VAD"][select_vad_module]["type"]
        )
        modules["vad"] = vad.create_instance(
            vad_type,
            config["VAD"][select_vad_module],
        )
        logger.bind(tag=TAG).info(f"初始化组件: vad成功 {select_vad_module}")

    # 初始化ASR模块
    if init_asr:
        select_asr_module = config["selected_module"]["ASR"]
        modules["asr"] = initialize_asr(config)
        logger.bind(tag=TAG).info(f"初始化组件: asr成功 {select_asr_module}")
    return modules


def initialize_tts(config):
    select_tts_module = config["selected_module"]["TTS"]
    # Web 设置页（/settings）的 TTS 开关（data/meeting_runtime.json）：
    #   tts_engine: config=跟随 selected_module.TTS（默认）/ moss / kokoro / edge
    #   tts_kokoro_sid: Kokoro 音色编号（覆盖 KokoroLocalTTS.sid）
    #   tts_moss_voice: MOSS-TTS-Nano 内置音色（覆盖 MossNanoTTS.voice）
    # TTS 实例在连接初始化时创建，所以改完要等设备下次连接（重连）才生效。
    _rs = None
    try:
        from core.meeting import runtime_settings as _rs
        _eng = _rs.get("tts_engine")
        if _eng == "moss" and "MossNanoTTS" in config.get("TTS", {}):
            select_tts_module = "MossNanoTTS"
        elif _eng == "kokoro" and "KokoroLocalTTS" in config.get("TTS", {}):
            select_tts_module = "KokoroLocalTTS"
        elif _eng == "edge" and "EdgeTTS" in config.get("TTS", {}):
            select_tts_module = "EdgeTTS"
    except Exception:
        _rs = None
    tts_config = config["TTS"][select_tts_module].copy()
    if _rs is not None and select_tts_module == "KokoroLocalTTS":
        try:
            tts_config["sid"] = _rs.get_int("tts_kokoro_sid")
        except Exception:
            pass
    if _rs is not None and select_tts_module == "MossNanoTTS":
        try:
            tts_config["voice"] = _rs.get("tts_moss_voice")
        except Exception:
            pass
        try:
            cid = str(_rs.get("tts_moss_clone") or "").strip()
            if cid:
                from core import voice_store
                p = voice_store.path_of(cid)
                if p:
                    tts_config["prompt_audio_path"] = p
        except Exception:
            pass
    tts_config.setdefault("tts_timeout", config.get("tts_timeout", 15))
    tts_type = (
        select_tts_module
        if "type" not in tts_config
        else tts_config["type"]
    )
    new_tts = tts.create_instance(
        tts_type,
        tts_config,
        str(config.get("delete_audio", True)).lower() in ("true", "1", "yes"),
    )
    return new_tts


def initialize_asr(config):
    select_asr_module = config["selected_module"]["ASR"]
    asr_type = (
        select_asr_module
        if "type" not in config["ASR"][select_asr_module]
        else config["ASR"][select_asr_module]["type"]
    )
    new_asr = asr.create_instance(
        asr_type,
        config["ASR"][select_asr_module],
        str(config.get("delete_audio", True)).lower() in ("true", "1", "yes"),
    )
    logger.bind(tag=TAG).info("ASR模块初始化完成")
    return new_asr


def initialize_voiceprint(asr_instance, config):
    """初始化声纹识别功能"""
    voiceprint_config = config.get("voiceprint")
    if not voiceprint_config:
        return False  

    # 应用配置
    if not voiceprint_config.get("url") or not voiceprint_config.get("speakers"):
        logger.bind(tag=TAG).warning("声纹识别配置不完整")
        return False
        
    try:
        asr_instance.init_voiceprint(voiceprint_config)
        logger.bind(tag=TAG).info("ASR模块声纹识别功能已动态启用")
        logger.bind(tag=TAG).info(f"配置说话人数量: {len(voiceprint_config['speakers'])}")
        return True
    except Exception as e:
        logger.bind(tag=TAG).error(f"动态初始化声纹识别功能失败: {str(e)}")
        return False
