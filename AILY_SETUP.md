# Usar el SDK de OpenHands con Aily/LiteLLM

El SDK admite una clave API y un `base_url` personalizados mediante LiteLLM.

1. Consulta los modelos disponibles con `aily codex --aily-models`.
2. Obtén la URL del gateway y tu clave personal ejecutando `aily get-api-key` en tu terminal. Ese comando imprime la clave; no la pegues en chats ni la guardes en Git.
3. Copia `.env.aily.example` a `.env.aily` y completa `LLM_API_KEY`, `LLM_BASE_URL` y `LLM_MODEL` con los valores de Aily. `.env.aily` está excluido de Git.
4. Desde la raíz del repo, ejecuta un ejemplo cargando el archivo de entorno:

   ```sh
   uv run --env-file .env.aily python examples/01_standalone_sdk/01_hello_world.py
   ```

El nombre de modelo debe coincidir con el identificador que Aily publica y que acepte LiteLLM. El acceso a herramientas del agente depende de que ese modelo y el gateway admitan tool calling.
