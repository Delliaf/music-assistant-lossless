# MusicProvider-контракт, используемый этим каркасом

Источник: `music_assistant/models/music_provider.py` из официального
[Music Assistant server](https://github.com/music-assistant/server), commit
`1c8a63308dfed7f4f940fa6314bf4c2adf56b44b`. Ниже перечислены только сигнатуры, реально
переопределённые каркасом; это не полный перечень возможностей базового класса.

```python
async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType: ...


@property
def is_streaming_provider(self) -> bool: ...


async def search(
    self, search_query: str, media_types: list[MediaType], limit: int = 5
) -> SearchResults: ...


async def get_library_artists(self) -> AsyncGenerator[Artist]: ...
async def get_library_albums(self) -> AsyncGenerator[Album]: ...
async def get_library_tracks(self) -> AsyncGenerator[Track]: ...


async def get_artist(self, prov_artist_id: str) -> Artist: ...
async def get_album(self, prov_album_id: str) -> Album: ...
async def get_track(self, prov_track_id: str) -> Track: ...
async def get_album_tracks(self, prov_album_id: str) -> list[Track]: ...


async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails: ...


async def get_audio_stream(
    self, streamdetails: StreamDetails, seek_position: int = 0
) -> AsyncGenerator[bytes]: ...
```

Каркас также наследует стандартные свойства/поведение `MusicProvider`, включая `mass`,
`manifest`, `config`, `domain`, `instance_id` и `supported_features`. При текущем локальном
каталоге `is_streaming_provider` возвращает `False`; аудио генерируется в памяти и объявляется
как `StreamType.CUSTOM`. Никакая сигнатура выше не означает наличие API, логина или подключения
к сервису.
