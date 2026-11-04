// Every call to the server goes through here, so the things that are easy to
// forget -- sending the cookie, attaching the CSRF token, turning a non-2xx
// response into a real Error -- happen once instead of at each call site.
const Api = {
  csrfToken: null,

  async request( path , options ) {
    const settings = options || {};
    let response;
    try {
      response = await fetch( path , {
        method: settings.method || "GET",
        // The session cookie is the only credential; without this an
        // authenticated request silently arrives as an anonymous one.
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: settings.body ? JSON.stringify( settings.body ) : undefined,
      } );
    } catch ( networkError ) {
      // Never reached the server, so only the browser can log it.
      Track.failed( path , 0 );
      throw networkError;
    }

    let payload = {};
    try {
      payload = await response.json();
    } catch ( parseError ) {
      payload = {};
    }

    if ( !response.ok ) {
      if ( response.status >= 500 ) Track.failed( path , response.status );
      const error = new Error( payload.error || response.statusText );
      error.status = response.status;
      // The whole body, for callers that need more than the code (the
      // Settings screen's problems list, a 409's current version).
      error.payload = payload;
      throw error;
    }
    return payload;
  },

  // Any state-changing call carries the per-session CSRF token in the body.
  // Wrapping it here means a new endpoint cannot forget it.
  async post( path , body ) {
    return this.request( path , {
      method: "POST",
      body: Object.assign( {} , body || {} , { csrf_token: this.csrfToken } ),
    } );
  },

  async me() {
    try {
      const payload = await this.request( "/api/me" );
      this.csrfToken = payload.csrf_token;
      return payload;
    } catch ( error ) {
      if ( error.status === 401 ) return { authenticated: false };
      throw error;
    }
  },

  // The one POST with no CSRF token: there is no session yet to hold one.
  // The server guards it by requiring this JSON body instead -- see the
  // login route on the server side.
  login( credential ) {
    return this.request( "/api/login" , { method: "POST" , body: { credential: credential } } );
  },

  // Invite links: no session yet either, so the same JSON-body rule as
  // login() applies. The credential always goes in the body.
  joinInfo( credential )                { return this.request( "/api/join/info" , { method: "POST" , body: { credential: credential } } ); },
  joinMatch( credential , name )        { return this.request( "/api/join/match" , { method: "POST" , body: { credential: credential , display_name: name } } ); },
  joinCreate( credential , name )       { return this.request( "/api/join/create" , { method: "POST" , body: { credential: credential , display_name: name } } ); },
  joinClaim( credential , userId , pin ) {
    return this.request( "/api/join/claim" , { method: "POST" , body: { credential: credential , user_id: userId , pin: pin || "" } } );
  },

  // expect is the name the caller believes is stored. The server refuses
  // with a 409 when it is not, so an undo never overwrites a rename made
  // somewhere else in the meantime.
  rename( displayName , expect ) {
    const body = { display_name: displayName };
    if ( expect !== undefined ) body.expect = expect;
    return this.post( "/api/account/rename" , body );
  },
  setPin( pin )                { return this.post( "/api/account/pin" , { pin: pin } ); },
  createMyLoginLink()          { return this.post( "/api/account/login-link" ); },
  logout()                     { return this.post( "/api/logout" ); },
  listTeam()                   { return this.request( "/api/team" ); },
  listUsers()                  { return this.request( "/api/admin/users" ); },
  createUser( name , role )    { return this.post( "/api/admin/users" , { display_name: name , role: role } ); },
  reissueLogin( userId )       { return this.post( "/api/admin/users/" + userId + "/reissue-login" ); },
  setDisabled( userId , flag ) { return this.post( "/api/admin/users/" + userId + "/disabled" , { disabled: flag } ); },
  revokeAccess( userId )       { return this.post( "/api/admin/users/" + userId + "/revoke-access" ); },
  deleteUser( userId )         { return this.post( "/api/admin/users/" + userId + "/delete" ); },
  listInvites()                { return this.request( "/api/admin/invite-links" ); },
  createInvite( label , maxUses , days ) {
    return this.post( "/api/admin/invite-links" , { label: label , max_uses: maxUses , days: days } );
  },
  revokeInvite( linkId )       { return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/revoke" ); },
  deleteInvite( linkId )       { return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/delete" ); },
  restoreInvite( linkId )      { return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/restore" ); },

  // API keys. createKey's expiresInDays is passed through as-is including null,
  // because the server reads absent as "use the default" and 0 as "never
  // expires" -- collapsing them here would lose the distinction.
  listKeys()                   { return this.request( "/api/keys" ); },
  createKey( name , role , expiresInDays ) {
    return this.post( "/api/keys" , { name: name , role: role , expires_in_days: expiresInDays } );
  },
  revokeKey( keyId )           { return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/revoke" ); },
  deleteKey( keyId )           { return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/delete" ); },
  restoreKey( keyId )          { return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/restore" ); },
  listAllKeys()                { return this.request( "/api/admin/keys" ); },
  revokeAnyKey( keyId )        { return this.post( "/api/admin/keys/" + encodeURIComponent( keyId ) + "/revoke" ); },
  deleteAnyKey( keyId )        { return this.post( "/api/admin/keys/" + encodeURIComponent( keyId ) + "/delete" ); },
  restoreAnyKey( keyId )       { return this.post( "/api/admin/keys/" + encodeURIComponent( keyId ) + "/restore" ); },

  // The activity log (owner only; the server answers anyone else with 404).
  // q is the search box as typed; the server parses it.
  logDays( query ) {
    return this.request( "/api/owner/logs/days" + this.query( { q: query } ) );
  },
  logDay( date , query , before ) {
    return this.request( "/api/owner/logs/days/" + encodeURIComponent( date ) + this.query( { q: query , before: before } ) );
  },
  logDownloadPath( date )      { return "/api/owner/logs/days/" + encodeURIComponent( date ) + "/download"; },
  deleteLogDay( date )         { return this.post( "/api/owner/logs/days/" + encodeURIComponent( date ) + "/delete" ); },
  pruneLogs()                  { return this.post( "/api/owner/logs/prune" ); },

  // Uploads. A chunk is raw bytes rather than JSON, so the CSRF token rides
  // in a header instead of the body -- the server checks it the same way.
  // A 409 carries "received": where the server wants the next chunk to start.
  startUpload( filename , size , batch ) {
    return this.post( "/api/uploads" , { filename: filename , size: size , batch: batch || null } );
  },
  async uploadChunk( uploadId , offset , blob ) {
    const response = await fetch( "/api/uploads/" + encodeURIComponent( uploadId ) + "/chunk?offset=" + offset , {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/octet-stream" , "X-CSRF-Token": this.csrfToken || "" },
      body: blob,
    } );
    let payload = {};
    try { payload = await response.json(); } catch ( parseError ) { payload = {}; }
    if ( !response.ok ) {
      const error = new Error( payload.error || response.statusText );
      error.status = response.status;
      error.received = payload.received;
      throw error;
    }
    return payload;
  },
  completeUpload( uploadId )   { return this.post( "/api/uploads/" + encodeURIComponent( uploadId ) + "/complete" ); },
  abortUpload( uploadId )      { return this.post( "/api/uploads/" + encodeURIComponent( uploadId ) + "/abort" ); },

  addYoutube( url )            { return this.post( "/api/jobs/youtube" , { url: url } ); },

  // Jobs: always the caller's own.
  listJobs()                   { return this.request( "/api/jobs" ); },
  getJob( jobId )              { return this.request( "/api/jobs/" + jobId ); },
  cancelJob( jobId )           { return this.post( "/api/jobs/" + jobId + "/cancel" ); },
  retryJob( jobId )            { return this.post( "/api/jobs/" + jobId + "/retry" ); },
  deleteJob( jobId , deleteGoogle ) {
    return this.post( "/api/jobs/" + jobId + "/delete" , { delete_google: Boolean( deleteGoogle ) } );
  },
  restoreJob( jobId )          { return this.post( "/api/jobs/" + jobId + "/restore" ); },
  deleteBatch( batch , deleteGoogle ) {
    return this.post( "/api/batches/delete" , { batch: batch , delete_google: Boolean( deleteGoogle ) } );
  },
  setSlidesExcluded( jobId , numbers , excluded ) {
    return this.post( "/api/jobs/" + jobId + "/slides/exclude" , { slides: numbers , excluded: excluded } );
  },
  // box: [x0, y0, x1, y1] as fractions of the frame, or null for full frames.
  setCrop( jobId , box )       { return this.post( "/api/jobs/" + jobId + "/crop" , { box: box } ); },
  detectCrop( jobId )          { return this.post( "/api/jobs/" + jobId + "/crop/detect" ); },
  setExcluded( jobId , n , excluded ) {
    return this.post( "/api/jobs/" + jobId + "/slides/" + n + "/exclude" , { excluded: excluded } );
  },
  deleteGslides( jobId )       { return this.post( "/api/jobs/" + jobId + "/gslides/delete" ); },
  // gslidesNew: make a separate Google deck instead of replacing the job's one.
  // formats: { pptx, pdf, gslides, gslides_new } -- each true or false.
  exportJob( jobId , formats ) {
    return this.post( "/api/jobs/" + jobId + "/export" , formats );
  },

  // A whole batch in one deck. With neither format ticked this only saves
  // the order and the videos left out.
  listCombined()               { return this.request( "/api/combined" ); },
  exportCombined( payload )    { return this.post( "/api/combined" , payload ); },
  deleteCombinedGslides( id )  { return this.post( "/api/combined/" + id + "/gslides/delete" ); },
  combinedPptxUrl( combo )     { return "/api/combined/" + combo.id + "/download/pptx"; },
  combinedPdfUrl( combo )      { return "/api/combined/" + combo.id + "/download/pdf"; },

  // URLs rather than calls: these are opened by <img> and download links.
  // ?r= changes when a job is re-run, so the long image cache is never stale.
  thumbUrl( job , n )          { return "/api/jobs/" + job.id + "/thumbs/" + n + "?r=" + job.run; },
  slideUrl( job , n )          { return "/api/jobs/" + job.id + "/slides/" + n + "?r=" + job.run; },
  // The uncropped capture -- the same picture as the thumbnail, full size.
  frameUrl( job , n )          { return "/api/jobs/" + job.id + "/frames/" + n + "?r=" + job.run; },
  pptxUrl( job )               { return "/api/jobs/" + job.id + "/download/pptx"; },
  pdfUrl( job )                { return "/api/jobs/" + job.id + "/download/pdf"; },
  imagesUrl( job )             { return "/api/jobs/" + job.id + "/download/images"; },

  googleStatus()               { return this.request( "/api/google" ); },
  googleConnect()              { return this.post( "/api/google/connect" ); },
  googleDisconnect()           { return this.post( "/api/google/disconnect" ); },

  // The app's Settings screen (app/core/settings.py). changes: { key: value | null },
  // where null puts a setting back to its default.
  getAppSettings()             { return this.request( "/api/settings" ); },
  saveAppSettings( changes )   { return this.post( "/api/settings" , { changes: changes } ); },

  // config.yaml as the Settings screen (owner only). version is the one
  // settings() returned; the server refuses a save against any other.
  settings()                   { return this.request( "/api/owner/settings" ); },
  saveSettings( version , changes ) {
    return this.post( "/api/owner/settings" , { version: version , changes: changes } );
  },

  // "?a=1&b=2" from the fields that have a value, or "" when none do.
  query( fields ) {
    const params = new URLSearchParams();
    Object.entries( fields ).forEach( function ( entry ) {
      if ( entry[ 1 ] !== undefined && entry[ 1 ] !== null && entry[ 1 ] !== "" ) params.set( entry[ 0 ] , String( entry[ 1 ] ) );
    } );
    const text = params.toString();
    return text ? "?" + text : "";
  },
};
