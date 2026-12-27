#!/bin/bash
#
# TinySonos Docker Run Script
#
# This script runs TinySonos in a Docker container with proper network access
# and volume mounting for your music library.
#
# See https://github.com/jasonacox/tinysonos
#
# CONFIGURATION:
# Edit the paths and settings below to match your system setup
#

# ============================================================================
# VOLUME CONFIGURATION
# ============================================================================

# Local path to your music directory (on the host machine)
# This directory will be mounted into the container as /media
# Examples:
#   "/mnt/music"     - Linux with mounted drive
#   "/media/library" - Standard Linux media path
#   "/Volumes/Music" - macOS external drive
MUSIC_DIR="/media"

# ============================================================================
# ENVIRONMENT VARIABLES
# ============================================================================

# M3UPATH: Path inside container where M3U playlists are located
M3U_PATH="/media"

# MEDIAPATH: Path inside container where music files are located  
MEDIA_PATH="/media"

# DROPPREFIX: Prefix to remove from M3U file paths (used when M3U files
# contain absolute paths that need to be adjusted for the container)
DROP_PREFIX="/media"

# ============================================================================
# OPTIONAL CONFIGURATION
# ============================================================================

# See the settings in README.md. Add them to the docker command below, e.g.
#   -e MEDIAHOST="10.0.1.5"   # Address the speakers use to get the music
#   -e PIN=1234               # Ask for this PIN before playlists or music are changed
#   -e UPLOADS=True           # Add music in the page. Also remove :ro after $MEDIA_PATH below.
#   -e DEBUGMODE=True         # Log every web request

# ============================================================================
# DOCKER RUN COMMAND
# ============================================================================

echo "Starting TinySonos Docker container..."
echo "  Music Directory: $MUSIC_DIR"
echo "  Container Path:  $MEDIA_PATH"
echo "  API Server:      http://localhost:8001"
echo "  Media Server:    http://localhost:54000"
echo ""

docker run \
  -d \
  --network host \
  -e M3UPATH="$M3U_PATH" \
  -e MEDIAPATH="$MEDIA_PATH" \
  -e DROPPREFIX="$DROP_PREFIX" \
  -v "$MUSIC_DIR":"$MEDIA_PATH":ro \
  -v tinysonos:/data \
  --name tinysonos \
  --user "$(id -u)" \
  --restart unless-stopped \
  jasonacox/tinysonos

# Check if container started successfully
if [ $? -eq 0 ]; then
    echo ""
    echo "✓ TinySonos container started successfully!"
    echo ""
    echo "Usage:"
    echo "  View logs:    docker logs -f tinysonos"
    echo "  Stop:         docker stop tinysonos"
    echo "  Restart:      docker restart tinysonos"
    echo "  Remove:       docker rm -f tinysonos"
    echo ""
    echo "Access the web interface at: http://localhost:8001"
else
    echo ""
    echo "✗ Failed to start TinySonos container"
    echo "  Check if a container named 'tinysonos' already exists:"
    echo "  docker ps -a | grep tinysonos"
    echo ""
    echo "  If it exists, remove it first:"
    echo "  docker rm -f tinysonos"
fi
